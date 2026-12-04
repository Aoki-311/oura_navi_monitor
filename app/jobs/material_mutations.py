"""Resume a single administrator-confirmed replacement or deletion receipt."""
import argparse
import os
from uuid import UUID

from app.jobs.material_registration import run_registration
from app.repositories.material_catalog import CATALOG
from app.services.material_mutations import MaterialMutations
from app.services.material_registration_driver import MaterialMutationDriver
from app.services.material_upload_batches import StoredOwner
from app.settings import get_settings


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--library", required=True, choices=tuple(CATALOG))
    parser.add_argument("--owner", required=True, type=StoredOwner)
    parser.add_argument("--batch", required=True, type=UUID)
    parser.add_argument("--retry", action="store_true")
    parser.add_argument("--dispatch-token", type=UUID)
    args = parser.parse_args()
    if os.environ.get("CLOUD_RUN_JOB") != MaterialMutationDriver.job_name or not get_settings().material_mutations_enabled:
        parser.error("このジョブでは差し替え・削除を実行できません。")
    execution = os.environ.get("CLOUD_RUN_EXECUTION")
    launch = {"dispatch_token": args.dispatch_token, "execution": execution} if args.dispatch_token or execution else {}
    receipt = run_registration(MaterialMutations(), CATALOG[args.library], args.owner.digest, args.batch,
                               retry=args.retry, active_states=MaterialMutationDriver.active_states, **launch)
    # A metadata review persists the receipt and intentionally ends this execution.
    # The administrator's confirmation starts a new execution of the same receipt.
    if receipt["state"] not in {"completed", "reviewing_metadata", "restored", "superseded"}:
        raise SystemExit("完了しなかった資料があります。資料管理の履歴でご確認ください。")


if __name__ == "__main__":
    main()
