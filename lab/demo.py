import tempfile,subprocess
from pathlib import Path
from .portal import serving
with tempfile.TemporaryDirectory() as d,serving(Path(d)/'portal.sqlite3') as (url,portal):
    print('本地函证门户',url,flush=True)
    subprocess.run(['node','lab/browser-smoke.cjs',url],check=True,timeout=30)
