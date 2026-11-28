"""Apply the first-upgrade download backport to an exact 6aa7864 image filesystem."""
import argparse
import hashlib
from pathlib import Path


LEGACY_ROUTER = "8786b600f57146c6025f1ca3eba58e09a169cfd514d7b68f7395e9f57cfc060b"


def adapt(root: Path) -> None:
    route = root / "app" / "routers" / "export.py"
    raw = route.read_bytes()
    if hashlib.sha256(raw).hexdigest() != LEGACY_ROUTER:
        raise ValueError("expected the unmodified 6aa7864 CSV router")
    source = raw.decode("utf-8")
    start = source.index("    return Response(", source.index("def download_export_job("))
    end = source.index("\n\n@router.delete", start)
    # Keep the original route's IAP dependency, owner and expiry checks.
    source = source[:start] + "    return download_response(job, repository)\n" + source[end:]
    route.write_text(source.replace("from app.csv_safety import", "from app.export_download import download_response\nfrom app.csv_safety import"), encoding="utf-8")
    if "from app.export_download import download_response" not in route.read_text():
        raise ValueError("could not bind the shared download implementation")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    adapt(parser.parse_args().root)
