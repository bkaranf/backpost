"""tools/build_release: the data dir (feed, releases) is BACKPOST_DATA_DIR, else data_dir from config.yaml in the
owner's data root (settings.json's folder), else the default beside the tool's own checkout. The owner database is
<owner data root>/<brand.DB_NAME>, never under BACKPOST_DATA_DIR (that names the data dir, not the data root)."""
import importlib.util
from pathlib import Path

from backpost import brand, frozen


def _build_release(monkeypatch, tmp_path):
    monkeypatch.setenv("BACKPOST_DATA_DIR", str(tmp_path / "load"))  # the import-time DATA_DIR reads nothing real
    path = Path(__file__).resolve().parents[1] / "tools" / "build_release.py"
    spec = importlib.util.spec_from_file_location("build_release_data_dir", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_data_dir_is_the_env_then_the_owner_config_then_the_default(monkeypatch, tmp_path):
    br = _build_release(monkeypatch, tmp_path)
    root = tmp_path / "owner-root"
    root.mkdir()
    monkeypatch.setattr(frozen, "configured_root_readonly", lambda: root)
    monkeypatch.setenv("BACKPOST_DATA_DIR", str(tmp_path / "from-env"))
    assert br.data_dir() == tmp_path / "from-env"
    monkeypatch.delenv("BACKPOST_DATA_DIR")
    (root / "config.yaml").write_text(f"data_dir: {tmp_path / 'from-config'}\n", encoding="utf-8")
    assert br.data_dir() == tmp_path / "from-config"
    (root / "config.yaml").unlink()
    assert br.data_dir() == Path(frozen.default_root(br.ROOT))


def test_owner_db_is_in_the_owner_data_root_whatever_the_data_dir(monkeypatch, tmp_path):
    br = _build_release(monkeypatch, tmp_path)
    root = tmp_path / "owner-root"
    monkeypatch.setattr(frozen, "configured_root", lambda: root)
    assert br.owner_db_path() == root / brand.DB_NAME
    monkeypatch.setattr(frozen, "configured_root", lambda: None)  # no settings.json: the tool's checkout default
    assert br.owner_db_path() == Path(frozen.default_root(br.ROOT)) / brand.DB_NAME
