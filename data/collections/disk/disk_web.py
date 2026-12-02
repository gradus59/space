"""Disk pages: folder tree, upload, viewers (md / pdf / drawio / image), md editing in the browser,
plus the sealed vault overlay (protect / unlock / unprotect / backup).

Route order matters: /view, /raw, /edit, /vault/* are registered before the catch-all folder
route, otherwise /disk/view/x.md would be treated as a folder path.
"""
from __future__ import annotations

import io
import mimetypes
import os
import shutil
import time
import uuid as uuidlib
import zipfile
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode, urlparse

import markdown
from send2trash import send2trash
from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse

import disk
import vault
import space_web

HERE = Path(__file__).resolve().parent
templates = space_web.templates(HERE / "templates")

# draw.io: редактор и просмотрщик ставятся скриптом get-drawio.ps1 (вендор в git не лежит).
# Без них страницы .drawio показывают подсказку, а не пустое место.
VENDOR = HERE.parents[1] / "core" / "server" / "static" / "vendor"
DRAWIO_SETUP = r"powershell -File data\core\server\static\vendor\get-drawio.ps1"


def _viewer_ok() -> bool:
    return (VENDOR / "viewer-static.min.js").is_file()


def _editor_ok() -> bool:
    return (VENDOR / "drawio" / "index.html").is_file()
router = APIRouter(prefix="/disk")

MAX_SEALED_BYTES = 256 * 1024 * 1024   # one file in/out of the vault (RAM-decrypted)


def _redirect(url: str) -> Response:
    """For fetch-driven forms: space.js follows X-Redirect."""
    return Response(status_code=204, headers={"X-Redirect": url})


def _ctx(request: Request, **kw) -> dict:
    return {"request": request, "section": "disk",
            "vault_setup": vault.is_setup(), "vault_open": vault.is_open(), **kw}


def _folder_url(rel: str) -> str:
    rel = disk.norm_rel(rel)
    return "/disk" + (f"/{quote(rel, safe='/')}" if rel else "")


def _view_url(rel: str) -> str:
    return "/disk/view/" + quote(disk.norm_rel(rel), safe="/")


def _crumbs(rel: str) -> list[dict]:
    crumbs, acc = [], []
    for part in [p for p in disk.norm_rel(rel).split("/") if p]:
        acc.append(part)
        crumbs.append({"name": part, "rel": "/".join(acc)})
    return crumbs


def _path_or_404(rel: str, *, must_be: str = "any") -> Path:
    """Plain-tree path only (no sealed resolution)."""
    try:
        path = disk.safe_path(rel)
    except disk.BadPath:
        raise HTTPException(404)
    if must_be == "file" and not path.is_file():
        raise HTTPException(404)
    if must_be == "dir" and not path.is_dir():
        raise HTTPException(404)
    return path


def _walk_or_404(rel: str) -> disk.WalkResult:
    w = disk.walk(rel)
    if w is None:
        raise HTTPException(404)
    return w


def _safe_next(next_: str) -> str:
    return next_ if next_.startswith("/disk") else "/disk"


def _err(msg: str) -> HTMLResponse:
    return HTMLResponse(f'<p class="error">{msg}</p>')


# Расшифрованное (текст, файлы, список внутри сейфа) не должно оставаться в кэше браузера:
# иначе «открытый текст никогда не лежит на диске» нарушается кешем самого браузера.
_NO_STORE = {"Cache-Control": "no-store"}


# ---------------------------------------------------------------- viewing (before the folder catch-all)

@router.get("/view/{rel:path}", response_class=HTMLResponse)
def view(request: Request, rel: str):
    w = _walk_or_404(rel)
    if w.mode == "locked":
        return _gate_page(request, next_=_view_url(rel))
    if w.mode == "broken":
        raise HTTPException(404, "стаб без данных в сейфе")
    if w.mode == "sealed_file":
        name = w.node["name"]
        kind = disk.kind_by_name(name)
        md_html = ""
        if kind == "md":
            text = vault.read_file(w.node).decode("utf-8", errors="replace")
            if text.strip():
                md_html = markdown.markdown(text, extensions=["tables", "fenced_code"])
        parent = disk.norm_rel(rel).rsplit("/", 1)[0] if "/" in disk.norm_rel(rel) else ""
        return templates.TemplateResponse(request, "view.html", _ctx(
            request, rel=disk.norm_rel(rel), name=name, kind=kind, md_html=md_html,
            crumbs=_crumbs(parent), folders=disk.all_folders(), parent_rel=parent, sealed=True,
            viewer_ok=_viewer_ok(), setup_cmd=DRAWIO_SETUP, raw_url="/disk/raw/" + quote(disk.norm_rel(rel), safe="/")), headers=_NO_STORE)
    if w.mode == "plain" and w.path.is_file():
        path = w.path
        kind = disk.kind_of(path)
        md_html = ""
        if kind == "md" and disk.read_text(path).strip():
            md_html = markdown.markdown(disk.read_text(path), extensions=["tables", "fenced_code"])
        parent = disk.norm_rel(rel).rsplit("/", 1)[0] if "/" in disk.norm_rel(rel) else ""
        return templates.TemplateResponse(request, "view.html", _ctx(
            request, rel=disk.norm_rel(rel), name=path.name, kind=kind, md_html=md_html,
            crumbs=_crumbs(parent), folders=disk.all_folders(), parent_rel=parent, sealed=False,
            viewer_ok=_viewer_ok(), setup_cmd=DRAWIO_SETUP, raw_url="/disk/raw/" + quote(disk.norm_rel(rel), safe="/")))
    raise HTTPException(404)


@router.get("/raw/{rel:path}")
def raw(rel: str):
    w = _walk_or_404(rel)
    if w.mode == "sealed_file":
        data = vault.read_file(w.node)
        media = mimetypes.guess_type(w.node["name"])[0] or "application/octet-stream"
        return Response(content=data, media_type=media, headers={
            "Content-Disposition": f"inline; filename*=UTF-8''{quote(w.node['name'])}",
            **_NO_STORE})
    if w.mode == "plain" and w.path.is_file():
        # inline, not attachment: the file must open in the window (embed, viewer).
        # Downloading is done by the <a download> link on the page.
        return FileResponse(w.path, filename=w.path.name, content_disposition_type="inline")
    raise HTTPException(404)


@router.get("/edit/{rel:path}", response_class=HTMLResponse)
def edit_page(request: Request, rel: str):
    w = _walk_or_404(rel)
    if w.mode == "locked":
        return _gate_page(request, next_=_view_url(rel))
    if w.mode == "sealed_file":
        if w.node.get("type") != "file":
            return RedirectResponse(_view_url(rel))
        kind = disk.kind_by_name(w.node["name"])
        if kind not in ("md", "drawio"):
            return RedirectResponse(_view_url(rel))
        content = vault.read_file(w.node).decode("utf-8", errors="replace")
        if kind == "drawio":
            return templates.TemplateResponse(request, "edit_drawio.html",
                                              _ctx(request, rel=disk.norm_rel(rel), name=w.node["name"],
                                                    content=content, sealed=True, editor_ok=_editor_ok(),
                                                    setup_cmd=DRAWIO_SETUP), headers=_NO_STORE)
        return templates.TemplateResponse(request, "edit.html",
                                          _ctx(request, rel=disk.norm_rel(rel), name=w.node["name"],
                                               content=content), headers=_NO_STORE)
    if w.mode == "plain" and w.path.is_file():
        kind = disk.kind_of(w.path)
        if kind not in ("md", "drawio"):
            return RedirectResponse(_view_url(rel))
        content = disk.read_text(w.path)
        if kind == "drawio":
            return templates.TemplateResponse(request, "edit_drawio.html",
                                              _ctx(request, rel=disk.norm_rel(rel), name=w.path.name,
                                                    content=content, sealed=False, editor_ok=_editor_ok(),
                                                    setup_cmd=DRAWIO_SETUP))
        return templates.TemplateResponse(request, "edit.html",
                                          _ctx(request, rel=disk.norm_rel(rel), name=w.path.name,
                                               content=content))
    raise HTTPException(404)


# ---------------------------------------------------------------- actions

@router.post("/save/{rel:path}")
def save(rel: str, content: str = Form(...)):
    """md — из текстового редактора, drawio — XML из встроенного редактора draw.io
    (для sealed шифруется в память: открытый текст на диск не попадает)."""
    w = _walk_or_404(rel)
    if w.mode == "locked":
        # 423 + JSON: страница редактора drawio по этому коду показывает баннер
        # «введите мастер-пароль» и повторяет сохранение, не теряя правки
        return JSONResponse({"error": "vault_locked"}, status_code=423)
    if w.mode == "sealed_file":
        if disk.kind_by_name(w.node["name"]) not in ("md", "drawio"):
            raise HTTPException(400, "править в браузере можно только .md и .drawio")
        vault.write_file(w.node, content.encode("utf-8"))
        return RedirectResponse(_view_url(rel), status_code=303)
    if w.mode == "plain" and w.path.is_file():
        if disk.kind_of(w.path) not in ("md", "drawio"):
            raise HTTPException(400, "править в браузере можно только .md и .drawio")
        w.path.write_text(content, encoding="utf-8", newline="\n")
        return RedirectResponse(_view_url(rel), status_code=303)
    raise HTTPException(404)


def _target_dir(to_rel: str) -> disk.WalkResult | None:
    """A folder that can accept files: plain dir, or an open sealed dir."""
    w = _walk_or_404(to_rel)
    if w.mode == "plain" and w.path.is_dir():
        return w
    if w.mode == "sealed_dir":
        return w
    return None


@router.post("/mkdir")
def mkdir(in_: str = Form("", alias="in"), name: str = Form(...)):
    clean = disk.sanitize_name(name)
    if not clean:
        return _err("Дайте папке имя.")
    w = _target_dir(in_)
    if w is None:
        return _err("Папка назначения не найдена (или сейф закрыт).")
    if w.mode == "sealed_dir":
        node = vault.add_folder(w.node, clean)
        return _redirect(_folder_url(f"{disk.norm_rel(in_)}/{node['name']}"))
    if (w.path / clean).exists():
        return _err(f"«{clean}» уже есть.")
    (w.path / clean).mkdir(parents=True)
    rel = disk.norm_rel(in_)
    return _redirect(_folder_url(f"{rel}/{clean}" if rel else clean))


@router.post("/new")
def new_file(in_: str = Form("", alias="in"), name: str = Form(...)):
    clean = disk.sanitize_name(name)
    if not clean:
        return _err("Дайте файлу имя.")
    if not clean.lower().endswith(".md"):
        clean += ".md"
    w = _target_dir(in_)
    if w is None:
        return _err("Папка назначения не найдена (или сейф закрыт).")
    if w.mode == "sealed_dir":
        node = vault.add_file(w.node, clean, b"")
        return _redirect("/disk/edit/" + quote(f"{disk.norm_rel(in_)}/{node['name']}", safe="/"))
    target = disk.unique_path(w.path, clean)
    target.write_text("", encoding="utf-8")
    return _redirect("/disk/edit/" + quote(target.relative_to(disk.ROOT).as_posix(), safe="/"))


@router.post("/move")
def move(path: str = Form(...), to: str = Form("")):
    src = _walk_or_404(path)
    dst = _target_dir(to)
    if dst is None:
        return _err("Куда: папка не найдена или сейф закрыт.")
    src_rel, to_rel = disk.norm_rel(path), disk.norm_rel(to)

    # self-move guards: plain folders by path prefix, sealed folders by tree position
    if src.mode == "plain" and src.path.is_dir():
        if to_rel == src_rel or to_rel.startswith(src_rel + "/"):
            return _err("Нельзя переместить папку в саму себя.")
    if src.mode in ("sealed_dir", "sealed_file") and dst.mode in ("sealed_dir", "sealed_file"):
        if src.node is dst.node:
            return _redirect(_folder_url(to_rel))
        if src.mode == "sealed_dir" and src.uuid == dst.uuid:
            sp, dp = list(src.parts), list(dst.parts)
            if dp[:len(sp)] == sp:
                return _err("Нельзя переместить папку в саму себя.")
    if src.mode == "plain" and dst.mode == "plain" and src.path.parent == dst.path:
        return _redirect(_folder_url(to_rel))

    # 1) plain -> plain
    if src.mode == "plain" and dst.mode == "plain":
        shutil.move(str(src.path), str(disk.unique_path(dst.path, src.path.name)))
        return _redirect(_folder_url(to_rel))

    # 2) plain -> sealed: encrypt on the way in
    if src.mode == "plain" and dst.mode == "sealed_dir":
        if src.path.is_file():
            data = src.path.read_bytes()
            if len(data) > MAX_SEALED_BYTES:
                return _err("Больше 256 МБ в сейф не класть (память).")
            vault.add_file(dst.node, src.path.name, data)
            src.path.unlink()
        else:
            node = vault.add_folder(dst.node, src.path.name)
            vault.absorb_children(src.path, node, disk)
            try:
                src.path.rmdir()
            except OSError:
                pass
        return _redirect(_folder_url(to_rel))

    # 3) stub top (whole protected item) -> plain: move the stub artifact, data untouched
    if src.mode in ("sealed_dir", "sealed_file") and src.is_stub_top and dst.mode == "plain":
        shutil.move(str(src.path), str(disk.unique_path(dst.path, src.path.name)))
        return _redirect(_folder_url(to_rel))

    # 4) stub top -> sealed folder: graft the whole tree, drop the artifact
    if src.mode in ("sealed_dir", "sealed_file") and src.is_stub_top and dst.mode == "sealed_dir":
        node = vault.graft_root(src.uuid, dst.node)
        if node is None:
            return _err("Данных этого стаба нет в сейфе.")
        if src.path.is_dir():
            vault.absorb_children(src.path, node, disk)   # strays are absorbed, not lost
            shutil.rmtree(src.path)
        else:
            src.path.unlink()
        return _redirect(_folder_url(to_rel))

    # 5) sealed inner -> plain: decrypt on the way out
    if src.mode in ("sealed_dir", "sealed_file") and dst.mode == "plain":
        vault.export_node(src.node, dst.path, disk)
        return _redirect(_folder_url(to_rel))

    # 6) sealed -> sealed: re-parent the node, blobs untouched
    if src.mode in ("sealed_dir", "sealed_file") and dst.mode == "sealed_dir":
        node = vault.detach_node(src.node)
        vault.attach_node(node, dst.node)
        return _redirect(_folder_url(to_rel))

    return _err("Такое перемещение не поддерживается.")



@router.post("/delete")
def delete(path: str = Form(...), back: str = Form("")):
    """Plain items go to the Windows Recycle Bin. Sealed items are destroyed for good
    (cipher without a key is unrecoverable by design) — that needs an open vault."""
    w = _walk_or_404(path)
    if w.mode == "broken":
        send2trash(str(w.path))          # just a dead stub: marker without data
        return _redirect(_folder_url(disk.norm_rel(back)) if back else "/disk")
    if w.mode == "locked":
        return _err("Сейф закрыт: откройте его, чтобы удалить защищённое.")
    if w.mode in ("sealed_dir", "sealed_file"):
        vault.delete_node(w.node)
        if w.is_stub_top:                # remove the stub artifact too
            if w.path.is_dir():
                shutil.rmtree(w.path)
            else:
                w.path.unlink()
        return _redirect(_folder_url(disk.norm_rel(back)) if back else "/disk")
    if w.mode == "plain":
        if w.path == disk.ROOT.resolve():
            raise HTTPException(400, "корень диска удалить нельзя")
        send2trash(str(w.path))
        return _redirect(_folder_url(disk.norm_rel(back)) if back else "/disk")
    raise HTTPException(404)


# ---------------------------------------------------------------- rename

def _sibling_taken(directory: Path, new_name: str, cur: Path) -> bool:
    """Есть ли в папке чужой объект с таким именем. Смена только регистра (тот же объект, NTFS)
    — не конфликт; имена сравниваются без учёта регистра — как их видит Windows."""
    if not directory.is_dir():
        return False
    for c in directory.iterdir():
        if c.name.lower() != new_name.lower() or _is_same(c, cur):
            continue
        return True
    return False


def _is_same(a: Path, b: Path) -> bool:
    try:
        return a.samefile(b)
    except OSError:
        return False


def _file_stub_taken(directory: Path, new_name: str, cur: Path) -> bool:
    """Файл-стаб живёт как '<new>.sealed' и виден как '<new>' — конфликт и с тем, и с другим."""
    if _sibling_taken(directory, new_name + vault.STUB_EXT, cur):
        return True
    plain = directory / new_name
    return plain.exists() and not _is_same(plain, cur)


def _after_rename(rel: str, new_name: str, *, file_item: bool, from_view: bool) -> str:
    """Куда вернуть: из листинга — тот же листинг; со страницы файла — новый адрес просмотра
    (старый умер); для папки — новый адрес папки."""
    parent = rel.rsplit("/", 1)[0] if "/" in rel else ""
    new_rel = f"{parent}/{new_name}" if parent else new_name
    if not file_item:
        return _folder_url(new_rel)
    return _view_url(new_rel) if from_view else _folder_url(parent)


@router.post("/rename")
def rename(path: str = Form(...), name: str = Form(""), back: str = Form("")):
    """Переименовать файл/папку: обычную, стаб сейфа или объект внутри открытого сейфа.
    Стаб: сначала артефакт на диске, потом имя корня в индексе — обрыв между этими шагами
    безвреден (листинг берёт имя со стаба, uuid в маркере не меняется, корень сиротой не станет).
    Внутри сейфа: только индекс; блобы привязаны к uuid и не перешифровываются."""
    w = _walk_or_404(path)
    rel = disk.norm_rel(path)
    if w.mode == "locked":
        return _err("Сейф закрыт: откройте его, чтобы переименовать защищённое.")
    if w.mode == "broken":
        return _err("У стаба нет данных в сейфе — переименование недоступно.")
    # имя проверяем раньше корня: пустое поле — всегда «Дайте имя»
    new = disk.sanitize_name(name)
    if not name.strip():
        return _err("Дайте имя.")
    if not new:
        return _err("В таком имени не останется ни одного допустимого символа — выберите другое.")
    folder_item = w.mode == "sealed_dir" or (w.mode == "plain" and w.path.is_dir())
    err = disk.check_new_name(name.strip(), is_dir=folder_item, rel=rel)
    if err:
        return _err(err)
    if not rel or (w.mode == "plain" and w.path == disk.ROOT.resolve()):
        return _err("Корень диска переименовать нельзя.")
    from_view = disk.norm_rel(back).startswith("view/")
    done = _after_rename(rel, new, file_item=not folder_item, from_view=from_view)

    # 1) обычный файл/папка: один rename на диске
    if w.mode == "plain":
        cur = w.path
        if cur.name == new:
            return _redirect(done)
        if _sibling_taken(cur.parent, new, cur):
            return _err(f"«{new}» уже есть в этой папке.")
        try:
            cur.rename(cur.with_name(new))
        except OSError:
            return _err("Не удалось переименовать — файл занят другим приложением?")
        return _redirect(done)

    # 2) сейф (объект внутри или корень-стаб): конфликты — по индексу
    node = w.node
    cur_name = w.root_name if w.is_stub_top else node["name"]
    if cur_name == new:
        return _redirect(done)
    if any(c is not node and c["name"].lower() == new.lower() for c in vault.siblings_of(node)):
        return _err(f"«{new}» уже есть в этой папке.")
    if w.is_stub_top:                      # 3) стаб: сначала диск, потом индекс
        artifact = w.path
        if artifact.is_file():
            if _file_stub_taken(artifact.parent, new, artifact):
                return _err(f"«{new}» уже есть в этой папке.")
            target = artifact.with_name(new + vault.STUB_EXT)
        else:
            if _sibling_taken(artifact.parent, new, artifact):
                return _err(f"«{new}» уже есть в этой папке.")
            target = artifact.with_name(new)
        try:
            artifact.rename(target)
        except OSError:
            return _err("Не удалось переименовать — папка занята другим приложением?")
    node["name"] = new
    node["mtime"] = int(time.time())
    vault.save_index()
    return _redirect(done)


@router.post("/upload")
async def upload(in_: str = Form("", alias="in"), files: list[UploadFile] = File(...)):
    w = _target_dir(in_)
    if w is None:
        return _err("Папка назначения не найдена (или сейф закрыт).")
    saved = 0
    for f in files:
        name = disk.sanitize_name(f.filename or "")
        if not name:
            continue
        if w.mode == "sealed_dir":
            data = await f.read()
            if len(data) > MAX_SEALED_BYTES:
                continue
            vault.add_file(w.node, name, data)
        else:
            with open(disk.unique_path(w.path, name), "wb") as out:
                while chunk := await f.read(1 << 20):
                    out.write(chunk)
        saved += 1
    url = _folder_url(in_)
    return _redirect(url + (f"?uploaded={saved}" if saved else ""))


@router.post("/replace")
async def replace(path: str = Form(...), back: str = Form(""), file: UploadFile = File(...)):
    """New content into the SAME file: name, place and sealed state stay (the upload-back
    leg of the edit-in-app round-trip: скачать → поправить в draw.io → заменить).
    Sealed files are re-encrypted in memory — plaintext never rests on disk."""
    w = _walk_or_404(path)
    if w.mode == "locked":
        return _err("Сейф закрыт: откройте его, чтобы заменить файл.")
    if w.mode == "sealed_file":
        data = await file.read()
        if len(data) > MAX_SEALED_BYTES:
            return _err("Больше 256 МБ в сейф не класть (память).")
        vault.write_file(w.node, data)
        return _redirect(_safe_next(back or _view_url(path)))
    if w.mode == "plain":
        if not w.path.is_file():
            return _err("Заменить можно только файл.")
        tmp = w.path.with_name(w.path.name + ".space-tmp")
        try:
            with open(tmp, "wb") as out:
                while chunk := await file.read(1 << 20):
                    out.write(chunk)
            os.replace(tmp, w.path)
        except OSError:
            tmp.unlink(missing_ok=True)
            return _err("Не удалось записать файл (занят другим приложением?).")
        return _redirect(_safe_next(back or _view_url(path)))
    return _err("Заменить можно только файл.")


@router.post("/open")
def open_local(path: str = Form(...), back: str = Form("/disk")):
    """Local server on this PC: open the file with its default Windows app (draw.io, Explorer...).
    Sealed files never go to disk in plaintext — the button is hidden for them."""
    w = _walk_or_404(path)
    if w.mode != "plain":
        return _err("Файл в сейфе нельзя открыть на ПК: он существует только расшифрованным в памяти.")
    try:
        os.startfile(str(w.path))  # noqa: S606 - Windows only, local only
    except OSError:
        pass
    return _redirect(back)


# ---------------------------------------------------------------- vault: gate / unlock / lock

def _gate_page(request: Request, next_: str, strays: int = 0, name: str = "",
               error: str = "", notice: str = "", pw_form: bool = False,
               recover_open: bool = False, key_value: str = "") -> HTMLResponse:
    if vault.is_open():
        return RedirectResponse(_safe_next(next_), status_code=303)
    mode = "setup" if not vault.is_setup() else "unlock"
    return templates.TemplateResponse(request, "gate.html",
                                      _ctx(request, mode=mode, next_=_safe_next(next_),
                                           strays=strays, name=name, error=error,
                                           notice=notice, pw_form=pw_form,
                                           recover_open=recover_open, key_value=key_value))


@router.get("/vault/gate", response_class=HTMLResponse)
def gate(request: Request, next_: str = Query("/disk", alias="next")):
    return _gate_page(request, next_)


def _recovery_url(next_: str = "/disk", new: bool = False) -> str:
    return "/disk/vault/recovery?" + ("new=1&" if new else "") + "next=" + quote(_safe_next(next_), safe="")


def _inner_next(next_: str) -> str:
    """The gate forwards the recovery page's own `next`; after setup the user lands on that
    page anyway, so its `next` becomes the destination (no hop through the page twice)."""
    if next_.startswith("/disk/vault/recovery?"):
        inner = parse_qs(urlparse(next_).query).get("next", [""])[0]
        if inner.startswith("/disk"):
            return inner
    return next_


@router.post("/vault/setup")
def vault_setup(pw1: str = Form(...), pw2: str = Form(...),
                next_: str = Form("/disk", alias="next")):
    if pw1 != pw2:
        return _gate_page(_fake_request(), next_, error="Пароли не совпадают.")
    try:
        key = vault.setup(pw1)
    except vault.VaultError as e:
        return _gate_page(_fake_request(), next_, error=str(e))
    # The new vault already has a recovery key: show it once before anything else.
    vault.stash_key(key)
    return RedirectResponse(_recovery_url(_inner_next(next_), new=True), status_code=303)


@router.post("/vault/unlock")
def vault_unlock(password: str = Form(...), next_: str = Form("/disk", alias="next")):
    if vault.is_open():
        return RedirectResponse(_safe_next(next_), status_code=303)
    try:
        vault.unlock(password)
    except vault.VaultError as e:
        return _gate_page(_fake_request(), next_, error=str(e))
    vault.drop_orphan_roots(disk.collect_stub_uuids())   # self-clean roots lost to crashes
    return RedirectResponse(_safe_next(next_), status_code=303)


@router.post("/vault/lock")
def vault_lock(back: str = Form("")):
    vault.lock()
    return RedirectResponse(_folder_url(disk.norm_rel(back)) if back else "/disk", status_code=303)


@router.post("/vault/passwd")
def vault_passwd(old: str = Form(...), new1: str = Form(...), new2: str = Form(...),
                 back: str = Form("/disk")):
    back = back if back.startswith("/disk") else "/disk"
    if new1 != new2:
        return _gate_page(_fake_request(), back, error="Новые пароли не совпадают.", pw_form=True)
    try:
        vault.change_password(old, new1)
    except vault.VaultError as e:
        return _gate_page(_fake_request(), back, error=str(e), pw_form=True)
    if vault.is_open():                       # direct POST while open: nothing to show
        return RedirectResponse(back, status_code=303)
    # The form lives on the closed gate: stay here, say it worked, let the new password open it.
    return _gate_page(_fake_request(), back,
                      notice="Пароль изменён. Откройте сейф новым паролем.")


@router.post("/vault/recover")
def vault_recover(key: str = Form(""), pw1: str = Form(""), pw2: str = Form(""),
                  next_: str = Form("/disk", alias="next")):
    """Forgotten master password: the recovery key opens the vault and sets a new password
    in one action (third card on the gate). Errors keep the card open and the typed key
    in place — 48 digits are painful to retype."""
    if vault.is_open():
        return RedirectResponse(_safe_next(next_), status_code=303)
    if pw1 != pw2:
        return _gate_page(_fake_request(), next_, error="Новые пароли не совпадают.",
                          recover_open=True, key_value=key)
    try:
        vault.recover(key, pw1)
    except vault.VaultError as e:
        return _gate_page(_fake_request(), next_, error=str(e), recover_open=True, key_value=key)
    vault.drop_orphan_roots(disk.collect_stub_uuids())   # same self-clean as after unlock
    return RedirectResponse(_safe_next(next_), status_code=303)


# ---------------------------------------------------------------- vault: recovery key

def _recovery_page(request: Request, next_: str, key: str = "", reissue: bool = False,
                   new: bool = False, error: str = "") -> HTMLResponse:
    created = vault.recovery_created()
    resp = templates.TemplateResponse(request, "recovery.html", _ctx(
        request, next_=_safe_next(next_), key=key, reissue=reissue, is_new=new, error=error,
        has=created is not None, created=created,
        created_h=datetime.fromtimestamp(created).strftime("%d.%m.%Y %H:%M") if created else ""),
        headers={"Cache-Control": "no-store"})   # the page with the key must not sit in a cache
    return resp


@router.get("/vault/recovery", response_class=HTMLResponse)
def recovery_page(request: Request, new: int = 0, next_: str = Query("/disk", alias="next")):
    """Recovery key of the open vault. ?new=1 — right after setup: the stashed key is shown
    (once: the next GET finds nothing to show)."""
    if not vault.is_open():
        return RedirectResponse("/disk/vault/gate?next=" + quote(_recovery_url(next_), safe=""), status_code=303)
    return _recovery_page(request, next_, key=vault.take_pending_key(), new=bool(new))


@router.post("/vault/recovery")
def recovery_create(request: Request, next_: str = Form("/disk", alias="next")):
    if not vault.is_open():
        return RedirectResponse("/disk/vault/gate?next=" + quote(_recovery_url(next_), safe=""), status_code=303)
    was = vault.has_recovery()
    try:
        key = vault.create_recovery()
    except vault.VaultError as e:
        return _recovery_page(request, next_, error=str(e))
    # The answer to the POST, not a redirect: F5 on a redirect would not bring the key back,
    # and on this page it (re)issues with a confirm — the old key dies either way.
    return _recovery_page(request, next_, key=key, reissue=was)


def _fake_request() -> Request:
    """Error re-render of the gate page outside a GET handler (templates need a request)."""
    scope = {"type": "http", "method": "POST", "path": "/disk", "headers": [],
             "query_string": b"", "root_path": ""}
    return Request(scope)


# ---------------------------------------------------------------- vault: protect / unprotect

@router.get("/vault/protect")
def protect(path: str = "", back: str = ""):
    w = _walk_or_404(path)
    if w.mode != "plain":
        return _err("Защитить можно только обычный файл или папку.")
    this = "/disk/vault/protect?" + urlencode({"path": path, "back": back})
    if not vault.is_setup() or not vault.is_open():
        return RedirectResponse("/disk/vault/gate?next=" + quote(this, safe=""), status_code=303)
    target = w.path
    if target == disk.ROOT.resolve():
        return _err("Корень диска защитить нельзя — создавайте папки.")
    if target.is_file():
        data = target.read_bytes()
        if len(data) > MAX_SEALED_BYTES:
            return _err("Больше 256 МБ в сейф не класть (память).")
        uid = str(uuidlib.uuid4())
        vault.create_root_file(target.name, data, uuid_=uid)
        stub = target.with_name(target.name + vault.STUB_EXT)
        stub.write_text(vault.marker_line(uid), encoding="utf-8")
        target.unlink()
    else:
        uid = str(uuidlib.uuid4())
        (target / vault.MARKER).write_text(vault.marker_line(uid), encoding="utf-8")
        node = vault.create_root_folder(target.name, uuid_=uid)
        vault.absorb_children(target, node, disk)
    return RedirectResponse(_folder_url(disk.norm_rel(back)) if back else "/disk", status_code=303)


@router.get("/vault/unprotect", response_class=HTMLResponse)
def unprotect_page(request: Request, path: str = "", back: str = ""):
    w = _walk_or_404(path)
    this = "/disk/vault/unprotect?" + urlencode({"path": path, "back": back})
    if w.mode == "locked":
        return RedirectResponse("/disk/vault/gate?next=" + quote(this, safe=""), status_code=303)
    if w.mode not in ("sealed_dir", "sealed_file") or not w.is_stub_top:
        raise HTTPException(404, "снять защиту можно только с защищённой папки/файла целиком")
    files = folders = 0
    size = 0

    def _count(n):
        nonlocal files, folders, size
        if n.get("type") == "file":
            files += 1
            size += n.get("size", 0)
        else:
            folders += 1
            for c in n["children"]:
                _count(c)

    _count(w.node)
    return templates.TemplateResponse(request, "unprotect.html", _ctx(
        request, path=disk.norm_rel(path), back=disk.norm_rel(back), name=w.root_name,
        is_file=w.mode == "sealed_file", files=files, folders=folders, size=disk._human_size(size)))


@router.post("/vault/unprotect")
def unprotect_do(path: str = Form(...), back: str = Form("")):
    w = _walk_or_404(path)
    if w.mode != "sealed_dir" and w.mode != "sealed_file":
        return _err("Сейф закрыт или это не защищённый объект.")
    if not w.is_stub_top:
        return _err("Снимать защиту можно только с папки/файла целиком (переместите наружу — расшифруется).")
    if w.mode == "sealed_file":
        vault.export_node(w.node, w.path.parent, disk)
        w.path.unlink()
    else:
        for c in list(w.node["children"]):      # children land inside the stub folder...
            vault.export_node(c, w.path, disk)
        vault.delete_node(w.node)
        (w.path / vault.MARKER).unlink(missing_ok=True)   # ...then the marker goes, folder is plain again
    return RedirectResponse(_folder_url(str(Path(disk.norm_rel(path)).parent.as_posix())), status_code=303)


# ---------------------------------------------------------------- vault: backup

@router.get("/vault/backup")
def backup():
    """Zip of the sealed store (all ciphertext + wrapped key). Safe to keep anywhere;
    the same master password opens it. Restore = put the files back into space-data/sealed/."""
    if not vault.is_setup():
        return _err("Сейф ещё не настроен — бэкапить нечего.")
    spool = io.BytesIO()
    with zipfile.ZipFile(spool, "w", zipfile.ZIP_STORED) as z:
        for p in sorted(vault.SEALED_DIR.rglob("*")):
            if p.is_file() and not p.name.endswith(".tmp"):
                z.write(p, p.relative_to(vault.SEALED_DIR).as_posix())

    def chunks():
        data = spool.getvalue()
        for i in range(0, len(data), 1 << 20):
            yield data[i:i + (1 << 20)]

    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    return StreamingResponse(chunks(), media_type="application/zip", headers={
        "Content-Disposition": f'attachment; filename="space-sealed-{stamp}.zip"'})


# ---------------------------------------------------------------- folders (catch-all, keep last)

@router.get("", response_class=HTMLResponse)
def root(request: Request, uploaded: int = 0):
    return _folder_page(request, "", uploaded)


@router.get("/{rel:path}", response_class=HTMLResponse)
def folder(request: Request, rel: str, uploaded: int = 0):
    return _folder_page(request, rel, uploaded)


def _folder_page(request: Request, rel: str, uploaded: int):
    w = disk.walk(rel)
    if w is None:
        raise HTTPException(404)
    if w.mode == "plain" and w.path.is_file() or w.mode == "sealed_file":
        return RedirectResponse(_view_url(rel))
    try:
        dirs, files = disk.listing(rel)
    except disk.BadPath:
        raise HTTPException(404)
    except disk.SealedLocked as e:
        return _gate_page(request, next_=_folder_url(rel), strays=e.strays,
                          name=disk.stub_display_name(w.path) if rel else "")
    except disk.SealedBroken as e:
        return HTMLResponse(f'<p class="error">{e}</p>', status_code=200)
    in_sealed = w.mode == "sealed_dir"
    return templates.TemplateResponse(request, "folder.html", _ctx(
        request, rel=disk.norm_rel(rel), crumbs=_crumbs(rel), dirs=dirs, files=files,
        folders=disk.all_folders(), uploaded=uploaded, in_sealed=in_sealed),
        headers=_NO_STORE if in_sealed else None)
