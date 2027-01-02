import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user, may_act_as_admin
from app.models.lab import LabMeta
from app.models.user import User
from app.openapi import COMMON_RESPONSES
from app.schemas.folder import FolderCreateRequest, FolderRenameRequest
from app.schemas.lab import OwnerTransferRequest
from app.schemas.user import UserRead
from app.services.async_utils import notify_after_mutation, run_mutation, wait_for_mutation
from app.services.cloud_inventory_service import SharedCloudReferenceError
from app.services.shared_network_service import assert_no_external_members_for_scope
from app.services.cluster.protocol import ClusterError
from app.services.cluster.registry import cluster_registry
from app.services.cluster.service import cluster_service
from app.services.folder_service import (
    FolderService,
    _normalize_folder_path,
    _safe_folder_path,
    account_folder,
    folder_mutation_lock,
)
from app.services.guacamole_db_service import forget_passwords_later
from app.services.lab_relocation import follow_moved_labs, relocation_lab_id, require_labs_stopped
from app.services.node_runtime_service import NodeRuntimeError, NodeRuntimeService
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
    if current_user.role != "admin":
        await _require_sole_ownership(current_user, folder, descendants)


async def _require_sole_ownership(current_user: UserRead, folder: str, descendants: list[LabMeta]) -> None:
    """Refuse unless every lab in the folder is registered to the caller."""
    if folder in {"", "Shared"} or any(lab.owner != current_user.username for lab in descendants):
        raise PermissionError("Access denied.")

    # Unregistered files have no provable owner, including in Shared.
    owned_paths = {f"/{lab.filename}" for lab in descendants}
    contents = await asyncio.to_thread(FolderService.list_folder, folder, recursive=True)
    if any(lab["path"] not in owned_paths for lab in contents["labs"]):
        raise PermissionError("Access denied.")


async def _find_account(db: AsyncSession, username: str) -> tuple[str, str] | None:
    """``(username, configured folder)`` of an account, or ``None``."""
    user = (await db.execute(select(User).where(User.username == username))).scalar_one_or_none()
    # Copied: a rollback or a failed commit expires the row.
    return (user.username, user.folder) if user is not None else None


async def _require_folder_stopped(prefix: str, descendants: list[LabMeta]) -> list[tuple[str, dict | None]]:
    """Read the labs under a folder that is about to move and refuse unless all are stopped."""
    row_ids = {lab.filename: getattr(lab, "id", None) for lab in descendants}
    folder_labs = await asyncio.to_thread(read_folder_labs, prefix, unique_ids=False)
    await require_labs_stopped(
        [(filename, data, row_ids.get(filename)) for filename, data in folder_labs]
    )
    return folder_labs


async def _move_folder_locked(
    db: AsyncSession,
    old_prefix: str,
    new_prefix: str,
    descendants: list[LabMeta],
    folder_labs: list[tuple[str, dict | None]],
    *,
    owner: str | None = None,
) -> None:
    """Move a folder, its rows (to ``owner`` when given) and its placements; the caller holds the folder lock."""
    row_ids = {lab.filename: getattr(lab, "id", None) for lab in descendants}
    moved = [
        (lab_id, filename, f"{new_prefix}/{filename[len(old_prefix) + 1:]}")
        for filename, data in folder_labs
        if (lab_id := relocation_lab_id(data, row_ids.get(filename)))
    ]
    FolderService.rename_folder(old_prefix, new_prefix)
    try:
        for lab in descendants:
            suffix = lab.filename[len(old_prefix) :].lstrip("/")
            lab.filename = "/".join(part for part in [new_prefix, suffix] if part)
            lab.path = f"/{lab.filename}"
            if owner is not None:
                lab.owner = owner
        await db.commit()
    except BaseException:
        try:
            FolderService.rename_folder(new_prefix, old_prefix)
        finally:
            await db.rollback()
        raise
    await follow_moved_labs(db, moved)


# Declared before ``PUT /{folder_path:path}``, which would take it.
@router.put(
    "/_/{folder_path:path}/owner",
    summary="Transfer a folder and its labs to another user",
    description="The folder moves into the new owner's folder, except under Shared/. Every node must be stopped.",
)
async def transfer_folder_owner(
    folder_path: str,
    request: OwnerTransferRequest,
    http_request: Request,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    is_admin = may_act_as_admin(http_request, current_user)

    def refused(code: int, message: str) -> tuple[dict, None]:
        return {"code": code, "status": "fail", "message": message}, None

    async def transfer_and_commit(folder: str) -> tuple[dict, dict | None]:
        """The response, and the audit detail when something changed."""
        if not _safe_folder_path(folder, for_mutation=True).is_dir():
            raise FileNotFoundError(f"Folder not found: {folder}")
        rows = await LabService(db).list_labs()
        descendants = [lab for lab in rows if lab.filename.startswith(f"{folder}/")]
        if not is_admin:
            if not descendants:
                raise PermissionError("Only an admin can transfer a folder that has no registered labs.")
            try:
                await _require_sole_ownership(current_user, folder, descendants)
            except PermissionError:
                raise PermissionError(
                    "Transferring other users' labs needs an admin account and, for a token, the admin scope."
                ) from None
        account = await _find_account(db, request.owner)
        if account is None:
            return refused(404, "User not found.")
        owner, configured = account
        previous = sorted({lab.owner for lab in descendants})
        new_folder = folder
        if not folder.startswith("Shared/") and previous != [owner]:
            try:
                home = account_folder(owner, configured)
            except ValueError as exc:
                return refused(409, f"{owner} has no folder to move this into: {exc}")
            if folder != home and not folder.startswith(f"{home}/"):
                new_folder = f"{home}/{folder.rsplit('/', 1)[-1]}"

        response = {
            "code": 200,
            "status": "success",
            "message": "Folder owner unchanged." if previous == [owner] else "Folder owner changed.",
            "data": {
                "old_path": f"/{folder}", "new_path": f"/{new_folder}",
                "owner": owner, "labs": len(descendants),
            },
        }
        if previous == [owner]:
            return response, None
        if new_folder != folder:
            if new_folder.startswith(f"{folder}/"):
                return refused(409, "A folder cannot be moved into itself.")
            # The path would tell a user another account's folder.
            taken = "The new owner's folder already has a folder with this name."
            if _safe_folder_path(new_folder, for_mutation=True).exists():
                return refused(409, f"/{new_folder} already exists." if is_admin else taken)
            if any(lab.filename.startswith(f"{new_folder}/") for lab in rows):
                return refused(409, f"Labs are still registered under /{new_folder}." if is_admin else taken)
        folder_labs = await _require_folder_stopped(folder, descendants)
        if new_folder != folder:
            # Without its parent, the rename would fall back to copying the folder.
            parent = _safe_folder_path(new_folder.rpartition("/")[0], for_mutation=True)
            parent.mkdir(parents=True, exist_ok=True)
            await _move_folder_locked(db, folder, new_folder, descendants, folder_labs, owner=owner)
        else:
            try:
                for lab in descendants:
                    lab.owner = owner
                await db.commit()
            except BaseException:
                await db.rollback()
                raise
        return response, {
            "from": previous, "to": owner, "path_from": f"/{folder}", "path_to": f"/{new_folder}",
            "labs": len(descendants),
        }

    try:
        folder = _normalize_folder_path(_scoped_folder_path(current_user, folder_path, treat_as_absolute=True))
        if folder in {"", "Shared"}:
            return {"code": 400, "status": "fail", "message": "The labs root and Shared cannot be transferred."}
        # The path stays, so the sender could still start a lab charged to the new owner.
        if not is_admin and folder.startswith("Shared/"):
            return {"code": 403, "status": "fail", "message": "An admin must transfer a folder under Shared/."}
        await cluster_service.require_state(db)
        async with folder_mutation_lock():
            (response, detail), cancelled = await wait_for_mutation(
                asyncio.create_task(transfer_and_commit(folder))
            )
    except FileNotFoundError as e:
        return {"code": 404, "status": "fail", "message": str(e)}
    except (FileExistsError, NotADirectoryError) as e:
        return {"code": 409, "status": "fail", "message": str(e)}
    except ValueError as e:
        return {"code": 400, "status": "fail", "message": str(e)}
    except PermissionError as e:
        return {"code": 403, "status": "fail", "message": str(e)}
    except IntegrityError:
        return {"code": 409, "status": "fail", "message": "The new owner's account is gone. Nothing was changed."}

    if detail is not None:
        await notify_after_mutation(
            audit_service.record(
                "folder.owner",
                actor=current_user.username,
                target_type="folder",
                target_id=response["data"]["new_path"],
                detail=detail,
            ),
            cancelled,
        )
    elif cancelled:
        raise asyncio.CancelledError
    return response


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
        folder_labs = await _require_folder_stopped(old_prefix, descendants)
        await _move_folder_locked(db, old_prefix, new_prefix, descendants, folder_labs)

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


#: ``(folder_prefix, descendant rows, read_folder_labs pairs)`` to a refusal, or ``None``.
FolderDeletePrecondition = Callable[
    [str, list[LabMeta], list[tuple[str, dict | None]]], Awaitable[dict | None]
]


async def delete_folder_guarded(
    folder_path: str,
    current_user: UserRead,
    db: AsyncSession,
    precondition: FolderDeletePrecondition | None = None,
) -> dict:
    """The folder delete, with an optional last check (#782).

    ``precondition`` runs under the same locks that cover the deletion, so what
    it verified is what gets deleted. Returning a response refuses the delete
    and nothing is changed. ``SharedCloudReferenceError`` is left to the caller,
    which decides how much of it the requester may read.
    """
    async def snapshot(folder_prefix: str):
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

        return descendants, folder_labs

    def same_snapshot(left_descendants, left_labs, right_descendants, right_labs) -> bool:
        left_rows = {
            (lab.filename, str(getattr(lab, "id", "")), str(getattr(lab, "owner", "")))
            for lab in left_descendants
        }
        right_rows = {
            (lab.filename, str(getattr(lab, "id", "")), str(getattr(lab, "owner", "")))
            for lab in right_descendants
        }
        return left_rows == right_rows and left_labs == right_labs

    async def delete_locked(folder_prefix: str, descendants, folder_labs) -> None:
        async with FolderService.delete_folder(folder_prefix):
            # QEMU graceful waits happen before this host-wide lock is acquired.
            # Cleanup here confirms stopped nodes, drops host state, then unlinks.
            await asyncio.to_thread(cleanup_folder_lab_runtime, folder_labs)
            try:
                for lab in descendants:
                    await db.delete(lab)
                await db.commit()
            except BaseException:
                await db.rollback()
                raise

    async def delete_all(folder_prefix: str) -> tuple[dict | None, list[tuple[str, dict | None]]]:
        async with folder_mutation_lock():
            descendants, folder_labs = await snapshot(folder_prefix)

        runtime = NodeRuntimeService()
        lock_plan: dict[str, set[int]] = {}
        qemu_plan: list[tuple[str, dict, int]] = []
        for filename, data in folder_labs:
            row = next((lab for lab in descendants if lab.filename == filename), None)
            lab_id = str((data or {}).get("id") or getattr(row, "id", "") or "")
            if not lab_id:
                continue
            nodes = (data or {}).get("nodes") or {}
            if not isinstance(nodes, dict):
                nodes = {}
            node_ids = {int(i) for i in nodes if str(i).isdecimal()}
            node_ids |= cluster_registry.remote_node_ids(lab_id)
            node_ids |= runtime.lab_runtime_node_ids(lab_id)
            lock_plan[lab_id] = node_ids
            for node_id in node_ids:
                node = nodes.get(str(node_id))
                local_runtime = runtime._runtime_record(
                    lab_id, node_id, include_stopped=True
                )
                if (
                    (isinstance(node, dict) and node.get("type") == "qemu")
                    or (local_runtime and local_runtime.get("kind") == "qemu")
                ):
                    qemu_plan.append((lab_id, data or {"id": lab_id, "nodes": {}}, node_id))

        try:
            async with AsyncExitStack() as exclusives:
                for lab_id, node_ids in lock_plan.items():
                    await exclusives.enter_async_context(
                        cluster_service.exclusive(lab_id, node_ids)
                    )

                if qemu_plan:
                    # Permission, shared-network and approval refusals precede
                    # VM shutdown. This short preflight releases IPAM before waits.
                    async with folder_mutation_lock():
                        current_descendants, current_labs = await snapshot(folder_prefix)
                        if not same_snapshot(
                            descendants, folder_labs, current_descendants, current_labs
                        ):
                            return {
                                "code": 409,
                                "status": "fail",
                                "message": "The folder changed while deletion was being prepared; retry.",
                            }, []
                        if precondition is not None:
                            refusal = await precondition(
                                folder_prefix, current_descendants, current_labs
                            )
                            if refusal is not None:
                                return refusal, []

                    for lab_id, data, node_id in qemu_plan:
                        await run_mutation(runtime.prestop_node, data, node_id)

                async with folder_mutation_lock():
                    current_descendants, current_labs = await snapshot(folder_prefix)
                    if not same_snapshot(
                        descendants, folder_labs, current_descendants, current_labs
                    ):
                        return {
                            "code": 409,
                            "status": "fail",
                            "message": "The folder changed while nodes were stopping; retry.",
                        }, []
                    if precondition is not None:
                        refusal = await precondition(
                            folder_prefix, current_descendants, current_labs
                        )
                        if refusal is not None:
                            return refusal, []
                    await delete_locked(folder_prefix, current_descendants, current_labs)
                    return None, current_labs
        finally:
            if cluster_registry.dirty:
                await cluster_service.flush(db)

    try:
        folder_prefix = _normalize_folder_path(_scoped_folder_path(current_user, folder_path, treat_as_absolute=True))
        (refusal, deleted_labs), cancelled = await wait_for_mutation(
            asyncio.create_task(delete_all(folder_prefix))
        )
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
    if refusal is not None:
        if cancelled:
            raise asyncio.CancelledError
        return refusal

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


@router.delete("/{folder_path:path}")
async def delete_folder(
    folder_path: str,
    current_user: UserRead = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        return await delete_folder_guarded(folder_path, current_user, db)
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
