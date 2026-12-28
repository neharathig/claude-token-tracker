"""The one place that talks to GitHub. Every method raises if the request fails."""
import json, ssl, urllib.request

try:
    import certifi
    _SSL_CTX = ssl.create_default_context(cafile=certifi.where())
except Exception:
    _SSL_CTX = ssl.create_default_context()

API       = "https://api.github.com/gists"
TIMEOUT   = 10    # seconds per request
MAX_PAGES = 10    # of 100 gists, when searching


class GistClient:
    def __init__(self, token, timeout=TIMEOUT):
        self.token, self.timeout = token, timeout

    def _call(self, url, body=None, method="GET"):
        request = urllib.request.Request(
            url, method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization": f"token {self.token}",
                     "Accept": "application/vnd.github+json",
                     "Content-Type": "application/json",
                     "User-Agent": "claude-token-tracker/1.0"})
        with urllib.request.urlopen(request, timeout=self.timeout, context=_SSL_CTX) as response:
            return json.loads(response.read())

    def find(self, filename):
        """ID of the first gist holding `filename`, or '' if there is none."""
        for page in range(1, MAX_PAGES + 1):
            gists = self._call(f"{API}?per_page=100&page={page}")
            for gist in gists:
                if filename in gist.get("files", {}):
                    return gist["id"]
            if len(gists) < 100:
                break
        return ""

    def files(self, gist_id):
        """{name: {"content": ...}} for one gist."""
        return self._call(f"{API}/{gist_id}")["files"]

    def create(self, description, contents):
        """Create a private gist from {name: text}. Returns its ID."""
        return self._call(API, {"description": description, "public": False,
                                "files": _files(contents)}, "POST")["id"]

    def update(self, gist_id, contents):
        """Replace the named files; other files in the gist are kept."""
        self._call(f"{API}/{gist_id}", {"files": _files(contents)}, "PATCH")


def _files(contents):
    return {name: {"content": text} for name, text in contents.items()}
