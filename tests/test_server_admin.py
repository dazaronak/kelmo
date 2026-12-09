import json

import pytest

from kelmo.errors import KelmoError
from kelmo import server_admin as admin
from kelmo.server import ServerProfile
from test_action_state import world_factory as world_factory  # noqa: F401


def test_an_enrolled_client_changes_only_when_its_enrollment_is_replaced_on_purpose(world_factory, tmp_path):
    world = world_factory()
    path = tmp_path / "server.json"
    admin.initialize(world.root, path, apply=True)
    first = admin.enroll(world.root, path, "laptop", "machine", apply=True)
    with pytest.raises(KelmoError, match="pass --replace") as refused:
        admin.enroll(world.root, path, "laptop", "machine", requester=True, apply=True)
    assert refused.value.code == "E_CONFLICT"
    assert ServerProfile.load(path).bindings.origin("laptop") is not None
    preview = admin.enroll(world.root, path, "laptop", "machine", requester=True, replace=True)
    assert preview["changed"] and not preview["applied"] and preview["replaced"]["requester"] is False
    # The preview spells out what the replacement changes, so a dropped authority is read before it is applied.
    assert (preview["before"]["requester"], preview["after"]["requester"]) == (False, True)
    assert preview["changes"] == ["requester: false -> true"]
    assert json.loads(path.read_bytes())["clients"][0]["requester"] is False
    applied = admin.enroll(world.root, path, "laptop", "machine", requester=True, replace=True, apply=True)
    assert applied["applied"] and applied["enrollment_revision"] == first["enrollment_revision"] + 1
    clients = json.loads(path.read_bytes())["clients"]
    assert len(clients) == 1 and clients[0]["requester"] is True
    # The same enrollment again changes nothing, with or without the flag.
    again = admin.enroll(world.root, path, "laptop", "machine", requester=True, replace=True, apply=True)
    assert not again["changed"] and "replaced" not in again
    dropped = admin.enroll(world.root, path, "laptop", "other", replace=True, apply=True)
    assert dropped["changes"] == ["machine_tag: machine -> other", "requester: true -> false"]


def test_a_running_server_drops_an_authority_the_profile_on_disk_no_longer_grants():
    from kelmo.server import Enrollment, OriginBindings, WriterIdentity

    def bindings(*clients):
        return OriginBindings("authority", WriterIdentity("authority", "local", 1), clients)

    loaded = bindings(Enrollment("laptop", "machine", True), Enrollment("desk", "machine"))
    origin = loaded.origin("laptop")
    loaded.require_requester(origin)
    # A grant on disk waits for the restart that loads it.
    loaded.narrow("desk", bindings(Enrollment("laptop", "machine", True), Enrollment("desk", "machine", True)))
    with pytest.raises(ValueError, match="REQUESTER"):
        loaded.require_requester(loaded.origin("desk"))
    # A revocation on disk holds from the next request, for the origin already issued.
    loaded.narrow("laptop", bindings(Enrollment("laptop", "machine"), Enrollment("desk", "machine")))
    with pytest.raises(ValueError, match="REQUESTER"):
        loaded.require_requester(origin)


def test_enrollment_and_interrupted_writer_rotation_recover_forward(world_factory, tmp_path, monkeypatch):
    world = world_factory()
    path, receipt = tmp_path / "server.json", tmp_path / "rotation.json"
    assert not admin.initialize(world.root, path)["applied"]
    assert not path.exists()
    assert admin.initialize(world.root, path, apply=True)["fenced"]
    assert admin.enroll(world.root, path, "laptop", "machine", apply=True)["changed"]
    assert not admin.enroll(world.root, path, "laptop", "machine", apply=True)["changed"]
    assert ServerProfile.load(path).bindings.origin("laptop").machine_tag == "machine"
    original = admin.write

    def fail_profile(selected, data, **kwargs):
        if selected == path:
            raise KelmoError("E_IO", "Synthetic profile write failure.")
        return original(selected, data, **kwargs)

    monkeypatch.setattr(admin, "write", fail_profile)
    with pytest.raises(KelmoError, match="Synthetic"):
        admin.rotate(world.root, path, "server", 1, receipt, apply=True)
    assert receipt.exists()
    assert admin.inspect(world.root, path)["writer_matches"] is False
    with pytest.raises(KelmoError, match="Stale archive writer"):
        world.service.archive_api.assert_writer()
    monkeypatch.setattr(admin, "write", original)
    recovered = admin.rotate(world.root, path, "server", 1, receipt, apply=True)
    assert recovered["applied"] and recovered["backup"]
    assert admin.inspect(world.root, path)["writer_matches"] is True
    assert json.loads(path.read_bytes())["writer"] == {"writer_id": "server", "epoch": 2}
    assert admin.rotate(world.root, path, "server", 1, receipt, apply=True)["backup"] is None
