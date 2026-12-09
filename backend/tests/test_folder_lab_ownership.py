from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.routers import folders
from app.schemas.folder import FolderRenameRequest
from app.services.cloud_inventory_service import SharedCloudReferenceError
from app.services.lab_service import LabService


@pytest.fixture()
def lab_tree(tmp_path, monkeypatch):
    settings = SimpleNamespace(LABS_DIR=tmp_path, TMP_DIR=tmp_path)
    for module in ("app.services.folder_service", "app.services.lab_service"):
        monkeypatch.setattr(f"{module}.get_settings", lambda: settings)
    monkeypatch.setattr(folders, "_annotate_running", AsyncMock())

    owners = {
        "personal/own.json": "alice",
        "personal/foreign.json": "bob",
        "projects/routing/own.json": "alice",
        "projects/routing/foreign.json": "bob",
        "private/foreign.json": "bob",
        "Shared/nested/team.json": "bob",
        "Shared/imported.json": None,
        "alice/unregistered.json": None,
    }
    for filename in owners:
        path = tmp_path / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}")
    rows = [
        SimpleNamespace(filename=filename, owner=owner)
        for filename, owner in owners.items()
        if owner is not None
    ]
    monkeypatch.setattr(LabService, "list_labs", AsyncMock(return_value=rows))
    return tmp_path, set(owners)


def _user(role: str, folder: str) -> SimpleNamespace:
    return SimpleNamespace(role=role, username="alice", folder=folder)


def _lab_paths(response: dict) -> set[str]:
    assert response["code"] == 200
    return {lab["path"] for lab in response["data"]["labs"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["user", "editor"])
@pytest.mark.parametrize("folder", ["/", "/personal"])
async def test_root_listing_filters_labs_by_registered_owner_or_shared(lab_tree, role, folder):
    response = await folders.list_root(current_user=_user(role, folder), db=None)
    assert _lab_paths(response) == {
        "/personal/own.json",
        "/projects/routing/own.json",
        "/Shared/nested/team.json",
        "/Shared/imported.json",
    }


@pytest.mark.asyncio
async def test_admin_root_listing_retains_all_labs(lab_tree):
    _, filenames = lab_tree
    response = await folders.list_root(current_user=_user("admin", "/"), db=None)
    assert _lab_paths(response) == {f"/{path}" for path in filenames}


@pytest.mark.asyncio
async def test_direct_folder_listing_filters_labs_and_keeps_owned_lab_navigation(lab_tree):
    user = _user("user", "/personal")
    parent = await folders.list_folder("projects", current_user=user, db=None)
    assert _lab_paths(parent) == set()
    assert {folder["path"] for folder in parent["data"]["folders"]} == {"/projects/routing"}
    assert _lab_paths(await folders.list_folder("projects/routing", current_user=user, db=None)) == {
        "/projects/routing/own.json",
    }
    assert _lab_paths(await folders.list_folder("Shared", current_user=user, db=None)) == {
        "/Shared/imported.json",
    }
    assert (await folders.list_folder("private", current_user=user, db=None))["code"] == 403


@pytest.mark.asyncio
async def test_folder_changes_require_ownership_of_descendant_labs(lab_tree):
    lab_root, _ = lab_tree
    user = _user("user", "/")
    renamed = await folders.rename_folder(
        "Shared/nested", FolderRenameRequest(path="/personal/moved"), current_user=user, db=None,
    )
    deleted = await folders.delete_folder("projects", current_user=user, db=None)
    unregistered = await folders.delete_folder("alice", current_user=user, db=None)
    assert renamed["code"] == deleted["code"] == unregistered["code"] == 403
    assert (lab_root / "Shared/nested/team.json").is_file()
    assert (lab_root / "projects/routing/foreign.json").is_file()
    assert (lab_root / "alice/unregistered.json").is_file()


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["user", "editor", "admin"])
async def test_folder_delete_conflict_hides_referencing_labs_from_non_admins(lab_tree, monkeypatch, role):
    references = [{"lab_path": "private/foreign.json", "network_name": "Private network"}]
    message = "Cannot delete: a shared network is used by another lab (Private lab)."

    def shared_network_in_use(_folder):
        raise SharedCloudReferenceError(message, references=references)

    monkeypatch.setattr(folders, "assert_no_external_members_for_scope", shared_network_in_use)
    # This endpoint reaches the shared-network check after proving ownership.
    lab_root, _ = lab_tree
    folder = lab_root / "owned"
    folder.mkdir()
    owned_lab = folder / "own.json"
    owned_lab.write_text("{}")
    LabService.list_labs.return_value = [SimpleNamespace(filename="owned/own.json", owner="alice")]

    response = await folders.delete_folder("owned", current_user=_user(role, "/"), db=None)

    assert response["code"] == 409
    assert owned_lab.is_file()
    if role == "admin":
        assert response["message"] == message
        assert response["data"]["references"] == references
    else:
        assert response == {
            "code": 409,
            "status": "fail",
            "message": "Cannot delete: a shared network is used by another lab.",
        }
