from copy import deepcopy

import pytest

from app import material_registration_contract as contract
from scripts.prepare_material_intake_pause import pause_settings
from test_material_writer_preflight import OLD, PREVIOUS, revision


def test_pause_plan_is_only_a_delta_for_the_reviewed_original_web():
    original = revision(PREVIOUS, contract.PAUSABLE_MATERIAL_IMAGE,
                        {"MATERIAL_REGISTRATION_ENABLED": "true", "UNRELATED_SETTING": "keep-private"})
    before = deepcopy(original)
    settings = pause_settings(original)
    assert before == original
    assert settings["baseRevision"] == PREVIOUS
    assert settings["updateEnv"] == dict.fromkeys(contract.FEATURE_FLAGS, "false")
    assert "keep-private" not in str(settings)
    paused = deepcopy(original)
    container = paused["spec"]["containers"][0]
    container.update(command=settings["command"], args=settings["args"],
                     env=[{"name": key, "value": value} for key, value in settings["updateEnv"].items()])
    assert contract.reviewed_pause_entrypoint(settings["image"], container)
    assert pause_settings(paused) == settings


@pytest.mark.parametrize("wrong", ["image", "service", "account", "command", "case", "duplicate"])
def test_pause_plan_rejects_unverified_source(wrong):
    source = revision(PREVIOUS, contract.PAUSABLE_MATERIAL_IMAGE, {"MATERIAL_REGISTRATION_ENABLED": "true"})
    spec = source["spec"]
    container = spec["containers"][0]
    if wrong == "image":
        source["status"]["imageDigest"] = OLD
    elif wrong == "service":
        source["metadata"]["labels"]["serving.knative.dev/service"] = "different-service"
    elif wrong == "account":
        spec["serviceAccountName"] = "different-account"
    elif wrong == "command":
        container["command"] = ["different-command"]
    elif wrong == "case":
        container["env"][0]["name"] = "material_registration_enabled"
    else:
        container["env"].append(container["env"][0].copy())
    with pytest.raises(ValueError):
        pause_settings(source)
