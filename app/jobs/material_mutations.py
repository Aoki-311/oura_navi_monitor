"""Resume a single administrator-confirmed replacement or deletion receipt."""
import argparse
import os
from uuid import UUID

from app.jobs.material_registration import launch_options, run_registration
from app.material_registration_contract import IMAGE_ENV, MUTATION_JOB_ENV, validate_mutation_name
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
    parser.add_argument("--release-handoff", action="store_true")
    args = parser.parse_args()
    name = os.getenv(MUTATION_JOB_ENV, "")
    try:
        validate_mutation_name(os.getenv(IMAGE_ENV, ""), name)
    except ValueError:
        parser.error("差し替え・削除用の Job が設定されていません。")
    settings = get_settings()
    if (os.getenv("CLOUD_RUN_JOB") != name or not settings.material_mutations_enabled
            or settings.material_registration_enabled or settings.material_storage_upload_enabled):
        parser.error("このジョブでは差し替え・削除を実行できません。")
    launch = launch_options(args, parser, mutation=True)
    receipt = run_registration(MaterialMutations(), CATALOG[args.library], args.owner.digest, args.batch,
                               retry=args.retry, active_states=MaterialMutationDriver.active_states, **launch)
    # A metadata review persists the receipt and intentionally ends this execution.
    # The administrator's confirmation starts a new execution of the same receipt.
    if receipt["state"] not in {"completed", "reviewing_metadata", "restored", "superseded"}:
        raise SystemExit("完了しなかった資料があります。資料管理の履歴でご確認ください。")


if __name__ == "__main__":
    main()
