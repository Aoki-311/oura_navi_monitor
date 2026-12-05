"""Index historical consents after stopping registration intake on old revisions."""
import argparse
import json

from app.repositories.material_catalog import CATALOG, authenticated_session
from app.repositories.material_storage import MaterialStorage
from app.services.material_admission_migration import migrate


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--library", required=True, choices=CATALOG)
    parser.add_argument("--old-intake-closed", required=True, action="store_true",
                        help="Confirm that no old web revision can accept further registrations.")
    parser.add_argument("--max-pages", type=int, default=20)
    args = parser.parse_args()
    lib = CATALOG[args.library]
    with authenticated_session() as http:
        result = migrate(MaterialStorage(http, lib), lib, max_pages=args.max_pages)
    print(json.dumps({k:v for k,v in result.items() if k != "cursor"}, ensure_ascii=False))
    return 0 if result["state"] == "completed" else 75


if __name__ == "__main__":
    raise SystemExit(main())
