"""Shell installers and dashboard JavaScript: syntax checks only (nothing is run)."""
import os, re, shutil, subprocess, tempfile, unittest

from tests import support
if support.app is None:
    raise unittest.SkipTest("menu bar app needs macOS")
from tests.support import ROOT, app
import dashboard_server


class Syntax(unittest.TestCase):
    @unittest.skipUnless(shutil.which("bash"), "bash not installed")
    def test_shell_scripts(self):
        for name in ("install.sh", "Install.command"):
            subprocess.run(["bash", "-n", os.path.join(ROOT, name)], check=True)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_dashboard_javascript(self):
        with open(os.path.join(ROOT, "admin_card.html"), encoding="utf-8") as f:
            pages = [dashboard_server.SETTINGS_HTML, f.read()]
        for page in pages:
            for script in re.findall(r"<script>(.*?)</script>", page, re.S):
                with tempfile.TemporaryDirectory() as folder:
                    path = os.path.join(folder, "s.js")
                    with open(path, "w", encoding="utf-8") as out:
                        out.write(script)
                    subprocess.run(["node", "--check", path], check=True)


# Just enough of a browser to run the dashboard script: every element is a plain object.
BROWSER = """
const els = {}, saved = {warn_at:50, stop_at:60, limit_h5:1, limit_h24:2, limit_d7:3,
  limit_d30:4, github_pat:'old', multi_user:false};
const el = () => ({style:{}, dataset:{}, value:'', setAttribute(){}, addEventListener(){},
  appendChild(){}, querySelectorAll:()=>[], getBoundingClientRect:()=>({left:0,width:1})});
global.document = {getElementById:id => els[id] ??= el(), querySelectorAll:()=>[],
  createElementNS:el, createElement:el};
global.setInterval = () => {};
global.setTimeout = () => {};
let posted;
global.fetch = async (url, opts) => { if(opts) posted = JSON.parse(opts.body);
  return {ok:true, json:async () => url === '/api/config' ? {...saved} : {}}; };
"""
EDIT_THEN_REFRESH = """
(async () => {
  await refresh();
  onWarn(33); onStop(77); onLim('h5', 999);
  els['github-pat'].value = 'new'; _limDirty = true;
  await refresh();
  await doSave();
  console.log(JSON.stringify([els.wi.value, posted.warn_at, posted.stop_at,
    posted.limit_h5, posted.github_pat]));
})();
"""


class DashboardBehaviour(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_refresh_keeps_unsaved_settings(self):
        script = re.findall(r"<script>(.*?)</script>", dashboard_server.SETTINGS_HTML, re.S)[0]
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "s.js")
            with open(path, "w", encoding="utf-8") as out:
                out.write(BROWSER + script + EDIT_THEN_REFRESH)
            done = subprocess.run(["node", path], capture_output=True, text=True, check=True)
        self.assertEqual(done.stdout.strip().splitlines()[-1], '[33,33,77,999,"new"]')

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_device_names_are_not_run_as_html(self):
        script = re.findall(r"<script>(.*?)</script>", dashboard_server.SETTINGS_HTML, re.S)[0]
        check = """
const bad = '<img src=x onerror="alert(1)">';
_renderDeviceLabels({[bad]: bad}, {[bad]: 'id'}, {});
_renderLegend('g-legend1', [bad, 'Neha']);
console.log(JSON.stringify([els['device-labels-inputs'].innerHTML, els['g-legend1'].innerHTML]));
"""
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "s.js")
            with open(path, "w", encoding="utf-8") as out:
                out.write(BROWSER + script + check)
            done = subprocess.run(["node", path], capture_output=True, text=True, check=True)
        html = done.stdout.strip().splitlines()[-1]
        self.assertNotIn("<img", html)
        self.assertIn("Neha", html)


if __name__ == "__main__":
    unittest.main()
