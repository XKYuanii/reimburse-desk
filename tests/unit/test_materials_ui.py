import subprocess
from pathlib import Path


def test_materials_clipboard_and_receipt(tmp_path):
    frontend = Path(__file__).resolve().parents[2] / "frontend"
    bundle = tmp_path / "materials.test.cjs"
    build = (
        "require('esbuild').buildSync({entryPoints:['tests/materials.test.tsx'], bundle:true,"
        "platform:'node', format:'cjs', jsx:'automatic', outfile:process.argv[1]})"
    )
    subprocess.run(["node", "-e", build, str(bundle)], cwd=frontend, check=True)
    subprocess.run(["node", "--test", str(bundle)], cwd=frontend, check=True)
