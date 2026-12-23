import asyncio
import logging
import time
from contextlib import AsyncExitStack

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user
from app.models.lab import LabMeta
from app.openapi import COMMON_RESPONSES
from app.schemas.folder import FolderCreateRequest, FolderRenameRequest
from app.schemas.user import UserRead
from app.services.async_utils import notify_after_mutation, run_mutation, wait_for_mutation
from app.services.cloud_inventory_service import SharedCloudReferenceError
from app.services.shared_network_service import assert_no_external_members_for_scope
from app.services.cluster.protocol import ClusterError
from app.services.cluster.registry import cluster_registry
from app.services.cluster.service import cluster_service
from app.services.folder_service import FolderService, _normalize_folder_path, folder_mutation_lock
from app.services.guacamole_db_service import forget_passwords_later
from app.services.lab_relocation import follow_moved_labs, relocation_lab_id, require_labs_stopped
from app.services.node_runtime_service import NodeRuntimeError
from app.services import audit_service
from app.services.lab_service import LabService, cleanup_folder_lab_runtime, read_folder_labs

logger = logging.getLogger("nova-ve.folders")

router = APIRouter(
    prefix="/api/folders",
    tags=["folders"],
    responses=COMMON_RESPONSES,
)


def _fmt_time(ts: float) -> str:
    return time.strftime("%d %b %Y %H:%M", time.localtime(ts))


def _user_root(current_user: UserRead) -> str:
    if getattr(current_user, "role", "admin") == "admin":
        return ""
    return getattr(current_user, "folder", "/").strip().replace("\\", "/").strip("/")


def _scoped_folder_path(current_user: UserRead, raw_path: str, treat_as_absolute: bool) -> str:
    normalized = raw_path.strip().replace("\\", "/").strip("/")
    # #285: /Shared is a real read-write space for every authenticated user,
    # resolved at the labs root — never prefixed into a scoped user's root.
    if normalized == "Shared" or normalized.startswith("Shared/"):
        return normalized
    root = _user_root(current_user)
    if not root:
        return normalized

    if not normalized:
        return root

    if normalized == root or normalized.startswith(f"{root}/"):
        return normalized

    if treat_as_absolute or raw_path.strip().startswith("/"):
        raise PermissionError("Access denied.")

    return f"{root}/{normalized}"


SHARED_OWNER = "*"  # rendered as "All users" by the UI (#322)
SYSTEM_OWNER = "system"
_SYSTEM_FOLDERS = {"Running", "Users"}


def folder_owner(path: str) -> str:
    """Owner of a folder path: top-level ``/<user>`` folders belong to that
    user (children inherit), ``/Shared`` belongs to every user, and the
    virtual ``Running``/``Users`` roots belong to the system."""
    top = path.strip("/").split("/", 1)[0]
    if not top:
        return SYSTEM_OWNER
    if top == "Shared":
        return SHARED_OWNER
    if top in _SYSTEM_FOLDERS:
        return SYSTEM_OWNER
    return top


def annotate_owners(result: dict, lab_owners: dict[str, str] | None = None) -> dict:
    """Add an additive ``owner`` field to every folder and lab entry."""
    lab_owners = lab_owners or {}
    for folder in result.get("folders", []):
        folder.setdefault("owner", folder_owner(folder["path"]))
    for lab in result.get("labs", []):
        lab.setdefault("owner", lab_owners.get(lab["path"]) or folder_owner(lab["path"].rsplit("/", 1)[0]))
    return result


async def _merge_db_labs(
    result: dict,
    db: AsyncSession,
    folder_path: str,
    recursive: bool = False,
    lab_ids: dict[str, str] | None = None,
    registered_owners: dict[str, str] | None = None,
) -> dict:
    """Union DB lab rows into a file-scan listing.

    ``lab_ids`` collects IDs for runtime annotation. ``registered_owners``
    collects trusted owners separately from the fallback display labels.
    """
    existing_paths = {lab["path"] for lab in result["labs"]}
    lab_owners = registered_owners if registered_owners is not None else {}
    folder_prefix = folder_path.strip("/")
    lab_service = LabService(db)

    for lab in await lab_service.list_labs():
        relative_filename = lab.filename.strip("/")
        if folder_prefix:
            if recursive:
                if not (relative_filename == folder_prefix or relative_filename.startswith(f"{folder_prefix}/")):
                    continue
            else:
                if "/" not in relative_filename:
                    continue
                if relative_filename.rsplit("/", 1)[0] != folder_prefix:
                    continue
        elif not recursive and "/" in relative_filename:
            continue

        # #284: a DB row whose backing file was removed out-of-band is a
        # ghost — never list it (the file scan below is authoritative for
        # what actually exists). The startup reconciliation drops the row.
        if not LabService.file_exists(lab.filename):
            logger.warning(
                "labs listing: skipping ghost lab row without backing file (filename=%s)",
                lab.filename,
            )
            continue

        path = f"/{relative_filename}"
        lab_owners[path] = lab.owner
        row_id = getattr(lab, "id", None)
        if lab_ids is not None and row_id:
            lab_ids[path] = str(row_id)
        if path in existing_paths:
            continue

        result["labs"].append(
            {
                "owner": lab.owner,
                "file": relative_filename.split("/")[-1],
                "path": path,
                "umtime": int(time.time()),
                "mtime": _fmt_time(time.time()),
                "spy": -1,
                "lock": False,
                "shared": 0,
            }
        )
    return annotate_owners(result, lab_owners)


def _within_folder(path: str, folder: str) -> bool:
    return not folder or path == folder or path.startswith(f"{folder}/")


def _limit_folder_listing(
    result: dict,
    current_user: UserRead,
    folder: str,
    registered_owners: dict[str, str],
) -> None:
    from app.routers.labs import _existing_lab_path, can_access_lab

    visible_labs = []
    visible_ancestors = set()
    for lab in result["labs"]:
        path = lab["path"]
        if not can_access_lab(current_user, path.strip("/"), registered_owners.get(path)):
            continue
        try:
            canonical = _existing_lab_path(path)
        except PermissionError:
            continue
        if path != f"/{canonical}":
            continue
        visible_labs.append(lab)
        parent = canonical.rpartition("/")[0]
        while parent and parent not in visible_ancestors:
            visible_ancestors.add(parent)
            parent = parent.rpartition("/")[0]

    root = _user_root(current_user)
    if folder and not (
        _within_folder(folder, root)
        or _within_folder(root, folder)
        or _within_folder(folder, "Shared")
        or folder in visible_ancestors
    ):
        raise PermissionError("Access denied.")

    visible_folders = []
    for entry in result["folders"]:
        path = entry["path"].strip("/")
        if not (_within_folder(path, root) or _within_folder(path, "Shared") or path in visible_ancestors):
            continue
        try:
            canonical = _existing_lab_path(path)
        except PermissionError:
            continue
        if path == canonical:
            visible_folders.append(entry)
    result["folders"] = visible_folders
    result["labs"] = visible_labs


async def _list_visible_folder(current_user: UserRead, db: AsyncSession, folder: str, *, recursive: bool) -> dict:
    from app.routers.labs import _existing_lab_path

    is_admin = current_user.role == "admin"
    if not is_admin and folder:
        folder = await asyncio.to_thread(_existing_lab_path, folder)

    # A non-admin may own a lab outside their configured folder. Inspect
    # descendants to decide whether an otherwise private folder is visible.
    scan_recursive = recursive or (
        not is_admin
        and not _within_folder(folder, _user_root(current_user))
        and not _within_folder(folder, "Shared")
    )
    result = await asyncio.to_thread(FolderService.list_folder, folder, recursive=scan_recursive)
    lab_ids: dict[str, str] = {}
    registered_owners: dict[str, str] = {}
    await _merge_db_labs(
        result, db, folder, recursive=scan_recursive, lab_ids=lab_ids, registered_owners=registered_owners,
    )
    if not is_admin:
        await asyncio.to_thread(_limit_folder_listing, result, current_user, folder, registered_owners)
        if scan_recursive and not recursive:
            for key in ("folders", "labs"):
                result[key] = [
                    item for item in result[key]
                    if item["path"].strip("/").rpartition("/")[0] == folder
                ]

    await _annotate_running(result, lab_ids)
    return result


async def _annotate_running(result: dict, lab_ids: dict[str, str]) -> None:
    """Attach ``nodes_running`` (#365) and ``resources`` totals (#477).

    Only the fallback read of a lab file for a lab without a DB row can
    block, and it stays off the event loop (#277).
    """
    await asyncio.to_thread(FolderService.annotate_running, result["labs"], lab_ids)
    await asyncio.to_thread(FolderService.annotate_resources, result["labs"], lab_ids)


@router.get("/", summary="List the root folder")
async def list_root(
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        result = await _list_visible_folder(current_user, db, "", recursive=True)
    except ValueError as e:
        return {
            "code": 400,
            "status": "fail",
            "message": str(e),
        }
    except PermissionError as e:
        return {
            "code": 403,
            "status": "fail",
            "message": str(e),
        }

    return {
        "code": 200,
        "status": "success",
        "message": "Successfully listed path (60007).",
        "data": result,
    }


@router.get("/{folder_path:path}")
async def list_folder(
    folder_path: str = "",
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        folder = _normalize_folder_path(folder_path)
        result = await _list_visible_folder(current_user, db, folder, recursive=False)
    except ValueError as e:
        return {
            "code": 400,
            "status": "fail",
            "message": str(e),
        }
    except PermissionError as e:
        return {
            "code": 403,
            "status": "fail",
            "message": str(e),
        }

    return {
        "code": 200,
        "status": "success",
        "message": "Successfully listed path (60007).",
        "data": result,
    }


@router.post("/")
async def create_folder(
    request: FolderCreateRequest,
    current_user: UserRead = Depends(get_current_user),
):
    try:
        scoped_path = _scoped_folder_path(current_user, request.path, treat_as_absolute=False)
        _, cancelled = await run_mutation(FolderService.create_folder_path, scoped_path, request.name)
    except FileExistsError as e:
        return {
            "code": 400,
            "status": "fail",
            "message": str(e),
        }
    except ValueError as e:
        return {
            "code": 400,
            "status": "fail",
            "message": str(e),
        }
    except PermissionError as e:
        return {
            "code": 403,
            "status": "fail",
            "message": str(e),
        }

    target_path = "/".join(
        part for part in [scoped_path.strip("/"), (request.name or "").strip("/")] if part
    )
    created_path = f"/{target_path}" if target_path else "/"
    await notify_after_mutation(
        audit_service.record(
            "folder.create",
            actor=current_user.username,
            target_type="folder",
            target_id=created_path,
            target_name=request.name or created_path,
        ),
        cancelled,
    )
    return {
        "code": 200,
        "status": "success",
        "message": "Folder created successfully.",
        "data": {"path": created_path},
    }


async def _require_folder_mutation_ownership(
    current_user: UserRead, folder: str, descendants: list[LabMeta],
) -> None:
    """A folder mutation must not change a lab the caller could not remove."""
    if current_user.role == "admin":
        return
    if folder in {"", "Shared"} or any(lab.owner != current_user.username for lab in descendants):
        raise PermissionError("Access denied.")

    # Unregistered files have no provable owner, including in Shared.
    owned_paths = {f"/{lab.filename}" for lab in descendants}
    contents = await asyncio.to_thread(FolderService.list_folder, folder, recursive=True)
    if any(lab["path"] not in owned_paths for lab in contents["labs"]):
        raise PermissionError("Access denied.")


@router.put("/{folder_path:path}")
async def rename_folder(
    folder_path: str,
    request: FolderRenameRequest,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    async def rename_and_commit(old_prefix: str, new_prefix: str) -> None:
        descendants = [
            lab for lab in await LabService(db).list_labs()
            if lab.filename == old_prefix or lab.filename.startswith(f"{old_prefix}/")
        ]
        await _require_folder_mutation_ownership(current_user, old_prefix, descendants)
        if current_user.role != "admin" and new_prefix == "Shared":
            raise PermissionError("Access denied.")
        row_ids = {lab.filename: getattr(lab, "id", None) for lab in descendants}
        folder_labs = await asyncio.to_thread(read_folder_labs, old_prefix, unique_ids=False)
        await require_labs_stopped(
            [(filename, data, row_ids.get(filename)) for filename, data in folder_labs]
        )
        moved = {
            lab_id: f"{new_prefix}/{filename[len(old_prefix) + 1:]}"
            for filename, data in folder_labs
            if (lab_id := relocation_lab_id(data, row_ids.get(filename)))
        }
        FolderService.rename_folder(old_prefix, new_prefix)
        try:
            for lab in descendants:
                suffix = lab.filename[len(old_prefix) :].lstrip("/")
                lab.filename = "/".join(part for part in [new_prefix, suffix] if part)
                lab.path = f"/{lab.filename}"
            await db.commit()
        except BaseException:
            try:
                FolderService.rename_folder(new_prefix, old_prefix)
            finally:
                await db.rollback()
            raise
        await follow_moved_labs(db, moved)

    try:
        old_prefix = _normalize_folder_path(_scoped_folder_path(current_user, folder_path, treat_as_absolute=True))
        new_prefix = _normalize_folder_path(_scoped_folder_path(current_user, request.path, treat_as_absolute=False))
        await cluster_service.require_state(db)
        async with folder_mutation_lock():
            _, cancelled = await wait_for_mutation(asyncio.create_task(rename_and_commit(old_prefix, new_prefix)))
    except FileNotFoundError as e:
        return {
            "code": 404,
            "status": "fail",
            "message": str(e),
        }
    except (FileExistsError, NotADirectoryError) as e:
        return {
            "code": 400,
            "status": "fail",
            "message": str(e),
        }
    except ValueError as e:
        return {
            "code": 400,
            "status": "fail",
            "message": str(e),
        }
    except PermissionError as e:
        return {
            "code": 403,
            "status": "fail",
            "message": str(e),
        }

    await notify_after_mutation(
        audit_service.record(
            "folder.rename",
            actor=current_user.username,
            target_type="folder",
            target_id=f"/{old_prefix}",
            detail={"from": f"/{old_prefix}", "to": f"/{new_prefix}" if new_prefix else "/"},
        ),
        cancelled,
    )
    return {
        "code": 200,
        "status": "success",
        "message": "Folder renamed successfully.",
        "data": {"old_path": f"/{old_prefix}", "new_path": f"/{new_prefix}" if new_prefix else "/"},
    }


@router.delete("/{folder_path:path}")
async def delete_folder(
    folder_path: str,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    async def delete_and_commit(folder_prefix: str) -> list[tuple[str, dict | None]]:
        descendants = [
            lab for lab in await LabService(db).list_labs()
            if lab.filename == folder_prefix or lab.filename.startswith(f"{folder_prefix}/")
        ]
        await _require_folder_mutation_ownership(current_user, folder_prefix, descendants)
        await asyncio.to_thread(assert_no_external_members_for_scope, folder_prefix)
        await cluster_service.require_state(db)
        # #556: read the labs before anything moves. Cleanup needs each
        # lab's nodes and networks, and an unreadable lab whose nodes a
        # compute host still holds refuses the delete, as deleting that lab
        # alone would.
        folder_labs = await asyncio.to_thread(read_folder_labs, folder_prefix)
        for filename, data in folder_labs:
            if data is None and cluster_registry.holds_lab_path(filename):
                raise ClusterError(
                    "host_unknown_state",
                    "A lab file cannot be read, and compute hosts still hold its nodes. Repair "
                    "the file before deleting the folder.",
                )
        try:
            async with AsyncExitStack() as exclusives:
                for _, data in folder_labs:
                    lab_id = str((data or {}).get("id") or "")
                    if not lab_id:
                        continue
                    nodes = data.get("nodes") or {}
                    if not isinstance(nodes, dict):
                        # The cleanup below refuses the lab the way deleting
                        # it alone would; don't guess its node ids here.
                        nodes = {}
                    node_ids = {int(i) for i in nodes if str(i).isdecimal()}
                    node_ids |= cluster_registry.remote_node_ids(lab_id)
                    await exclusives.enter_async_context(cluster_service.exclusive(lab_id, node_ids))
                async with FolderService.delete_folder(folder_prefix):
                    # #556: stop each lab's nodes and drop its host state
                    # before the files go, the way deleting that lab does.
                    # A failure restores the folder with every file in place.
                    await asyncio.to_thread(cleanup_folder_lab_runtime, folder_labs)
                    try:
                        for lab in descendants:
                            await db.delete(lab)
                        await db.commit()
                    except BaseException:
                        await db.rollback()
                        raise
        finally:
            if cluster_registry.dirty:
                await cluster_service.flush(db)
        return folder_labs

    try:
        folder_prefix = _normalize_folder_path(_scoped_folder_path(current_user, folder_path, treat_as_absolute=True))
        async with folder_mutation_lock():
            deleted_labs, cancelled = await wait_for_mutation(
                asyncio.create_task(delete_and_commit(folder_prefix))
            )
    except SharedCloudReferenceError as e:
        if current_user.role != "admin":
            return {
                "code": 409,
                "status": "fail",
                "message": "Cannot delete: a shared network is used by another lab.",
            }
        return {
            "code": 409,
            "status": "fail",
            "message": e.message,
            "data": {"references": e.references},
        }
    except ClusterError as e:
        return e.envelope()
    except NodeRuntimeError as e:
        return {
            "code": 409,
            "status": "fail",
            "message": str(e),
        }
    except FileNotFoundError as e:
        return {
            "code": 404,
            "status": "fail",
            "message": str(e),
        }
    except PermissionError as e:
        return {
            "code": 403,
            "status": "fail",
            "message": str(e),
        }
    except (OSError, ValueError) as e:
        return {
            "code": 400,
            "status": "fail",
            "message": str(e),
        }

    # #556: forget what each deleted lab saved for its consoles, the way
    # deleting that lab does. The Guacamole clear is a background task, so a
    # database that is down costs a warning instead of a stalled delete.
    from app.routers.labs import _forget_console_credentials

    for _, data in deleted_labs:
        nodes = (data or {}).get("nodes")
        lab_id = str((data or {}).get("id") or "")
        if not lab_id or not isinstance(nodes, dict) or not nodes:
            continue
        await asyncio.to_thread(_forget_console_credentials, lab_id, nodes.values())
        forget_passwords_later(lab_id, {int(i) for i in nodes if str(i).isdecimal()})
    if cluster_registry.enabled:
        for _, data in deleted_labs:
            lab_id = str((data or {}).get("id") or "")
            if lab_id:
                await cluster_service.tombstone_lab(db, lab_id)

    await notify_after_mutation(
        audit_service.record(
            "folder.delete",
            actor=current_user.username,
            target_type="folder",
            target_id=f"/{folder_prefix}",
        ),
        cancelled,
    )
    return {
        "code": 200,
        "status": "success",
        "message": "Folder deleted successfully.",
    }
