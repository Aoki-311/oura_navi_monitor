# 云端状态快照

只读查询于 2026-12-06T23:21:37+09:00。

接手后的第一步是再次读取实际构建、标签和正式流量。

```json
{
  "checkedJST": "2026-12-06T23:21:37+09:00",
  "build": {
    "id": "8cc33ad0-03ea-43a1-894f-03257b45eedb",
    "status": "SUCCESS",
    "finishTime": "2026-12-06T14:16:56.035160Z",
    "steps": [
      {
        "id": "precheck-files",
        "status": "SUCCESS"
      },
      {
        "id": "precheck-python-compile",
        "status": "SUCCESS"
      },
      {
        "id": "precheck-frontend-syntax",
        "status": "SUCCESS"
      },
      {
        "id": "docker-build",
        "status": "SUCCESS"
      },
      {
        "id": "candidate-browser-contract",
        "status": "SUCCESS"
      },
      {
        "id": "docker-push",
        "status": "SUCCESS"
      },
      {
        "id": "cloud-run-deploy",
        "status": "SUCCESS"
      },
      {
        "id": "verify-candidate",
        "status": "SUCCESS"
      }
    ],
    "logUrl": "https://console.cloud.google.com/cloud-build/builds;region=us-central1/8cc33ad0-03ea-43a1-894f-03257b45eedb?project=643644246736",
    "approval": {
      "state": "APPROVED"
    }
  },
  "service": {
    "name": "projects/lcs-developer-483404/locations/us-central1/services/oura-navi-monitor",
    "generation": "115",
    "scaling": {
      "minInstanceCount": 1,
      "maxInstanceCount": 100
    },
    "observedGeneration": "115",
    "latestReadyRevision": "projects/lcs-developer-483404/locations/us-central1/services/oura-navi-monitor/revisions/oura-navi-monitor-990f604-8cc33ad0",
    "trafficStatuses": [
      {
        "revision": "oura-navi-monitor-990f604-8cc33ad0",
        "tag": "candidate",
        "uri": "https://candidate---oura-navi-monitor-qauqyr75hq-uc.a.run.app"
      },
      {
        "revision": "oura-navi-monitor-c86bd92-c764fcaf",
        "percent": 100
      }
    ]
  },
  "reachableRevisions": [
    {
      "name": "oura-navi-monitor-990f604-8cc33ad0",
      "image": "us-central1-docker.pkg.dev/lcs-developer-483404/cloud-run-source-deploy/oura-navi-monitor@sha256:b5ccfa11dba2eafe9566138214998cc9e591b3ee1ee7bd2cea2c8fc31d932a9f",
      "account": "lcs-agent@lcs-developer-483404.iam.gserviceaccount.com",
      "flags": {
        "MATERIAL_REGISTRATION_ENABLED": "true",
        "MATERIAL_STORAGE_UPLOAD_ENABLED": "true",
        "MATERIAL_MUTATIONS_ENABLED": "false",
        "MATERIAL_REGISTRATION_IMAGE": "us-central1-docker.pkg.dev/lcs-developer-483404/cloud-run-source-deploy/oura-navi-monitor@sha256:b5ccfa11dba2eafe9566138214998cc9e591b3ee1ee7bd2cea2c8fc31d932a9f",
        "MATERIAL_REGISTRATION_PROTOCOL": "2",
        "MATERIAL_MUTATION_JOB": "oura-navi-monitor-rag-mutate-b5ccfa11dba2eafe"
      },
      "ready": [
        {
          "type": "Ready",
          "state": "CONDITION_SUCCEEDED"
        }
      ]
    },
    {
      "name": "oura-navi-monitor-c86bd92-c764fcaf",
      "image": "us-central1-docker.pkg.dev/lcs-developer-483404/cloud-run-source-deploy/oura-navi-monitor@sha256:a91380df153481fa25548abefd09b0b3a89d8541602eb4420b95a2ccd181e738",
      "account": "lcs-agent@lcs-developer-483404.iam.gserviceaccount.com",
      "flags": {
        "MATERIAL_REGISTRATION_ENABLED": "true",
        "MATERIAL_STORAGE_UPLOAD_ENABLED": "true",
        "MATERIAL_MUTATIONS_ENABLED": "false",
        "MATERIAL_REGISTRATION_IMAGE": "us-central1-docker.pkg.dev/lcs-developer-483404/cloud-run-source-deploy/oura-navi-monitor@sha256:a91380df153481fa25548abefd09b0b3a89d8541602eb4420b95a2ccd181e738",
        "MATERIAL_REGISTRATION_PROTOCOL": "2",
        "MATERIAL_MUTATION_JOB": "oura-navi-monitor-rag-mutate"
      },
      "ready": [
        {
          "type": "Ready",
          "state": "CONDITION_SUCCEEDED"
        }
      ]
    }
  ],
  "candidateJobs": [
    {
      "name": "oura-navi-monitor-rag-add-b5ccfa11dba2eafe",
      "image": "us-central1-docker.pkg.dev/lcs-developer-483404/cloud-run-source-deploy/oura-navi-monitor@sha256:b5ccfa11dba2eafe9566138214998cc9e591b3ee1ee7bd2cea2c8fc31d932a9f",
      "account": "oura-navi-monitor@lcs-developer-483404.iam.gserviceaccount.com",
      "state": "CONDITION_SUCCEEDED"
    },
    {
      "name": "oura-navi-monitor-rag-mutate-b5ccfa11dba2eafe",
      "image": "us-central1-docker.pkg.dev/lcs-developer-483404/cloud-run-source-deploy/oura-navi-monitor@sha256:b5ccfa11dba2eafe9566138214998cc9e591b3ee1ee7bd2cea2c8fc31d932a9f",
      "account": "oura-navi-monitor@lcs-developer-483404.iam.gserviceaccount.com",
      "state": "CONDITION_SUCCEEDED"
    }
  ]
}
```

应用修复提交为 990f60498df64031d429c72885c5e59261391db2。本次交接文档单独提交。完整 H01–H10 见 [主线交接](MAINLINE_HANDOFF.md)。
