"""Shell installers and dashboard JavaScript: syntax checks only (nothing is run)."""
import os, re, shutil, subprocess, tempfile, unittest

from tests.support import ROOT, app


class Syntax(unittest.TestCase):
    @unittest.skipUnless(shutil.which("bash"), "bash not installed")
    def test_shell_scripts(self):
        for name in ("install.sh", "Install.command"):
            subprocess.run(["bash", "-n", os.path.join(ROOT, name)], check=True)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_dashboard_javascript(self):
        with open(os.path.join(ROOT, "admin_card.html"), encoding="utf-8") as f:
            pages = [app.SETTINGS_HTML, f.read()]
        for page in pages:
            for script in re.findall(r"<script>(.*?)</script>", page, re.S):
                with tempfile.TemporaryDirectory() as folder:
                    path = os.path.join(folder, "s.js")
                    with open(path, "w", encoding="utf-8") as out:
                        out.write(script)
                    subprocess.run(["node", "--check", path], check=True)


if __name__ == "__main__":
    unittest.main()
