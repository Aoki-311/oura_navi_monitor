"""Entry point for the production Monitor document-maintenance Cloud Run Job."""
import os

import requests

from app.services.rag_commands import Commands, JOB


def main():
    if os.environ.get("CLOUD_RUN_JOB") != JOB.rsplit("/", 1)[-1]:
        raise RuntimeError("資料の操作は本番用の指定 Job に限ります")
    response = requests.get(
        "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/email",
        headers={"Metadata-Flavor": "Google"}, timeout=3,
    )
    response.raise_for_status()
    if response.text.strip() != "oura-navi-monitor@lcs-developer-483404.iam.gserviceaccount.com":
        raise RuntimeError("資料管理 Job の実行サービスアカウントを確認してください")
    Commands().drain()


if __name__ == "__main__":
    main()
