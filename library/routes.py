import asyncio
import logging

from fastapi import APIRouter, HTTPException, Request
from api.deps import Runtime

router = APIRouter()
log = logging.getLogger("mibox")


# ==================== 音乐库 ====================
@router.get("/api/library")
async def api_library(
    state: Runtime,
    q: str = "", folder: str = "", artist: str = "",
    limit: int = 100, offset: int = 0,
):
    """曲库查询：q=关键词 / folder=文件夹 / artist=歌手，都不给就是全部歌曲"""
    lib = state.library
    if q:
        songs = lib.search(q)
    elif folder:
        songs = lib.by_folder(folder)
    elif artist:
        songs = lib.by_artist(artist)
    else:
        songs = lib.all()
    return {
        "total": len(songs),
        "library_total": len(lib.all()),
        "songs": [s.to_dict() for s in songs[offset:offset + limit]],
    }


@router.get("/api/folders")
async def api_folders(state: Runtime):
    """文件夹（音乐目录下的子目录）-> 曲目数"""
    return state.library.folders()


@router.get("/api/artists")
async def api_artists(state: Runtime):
    """歌手 -> 曲目数（歌手取自音频标签，无标签时按"歌手 - 歌名"猜）"""
    return state.library.artists()


@router.get("/api/playlists")
async def api_playlists(state: Runtime):
    """歌单名 -> 曲目数（用户自定义歌单，不是子目录）"""
    return state.library.playlists()


@router.post("/api/library/scan")
async def api_scan(state: Runtime):
    # scan 现在是同步函数，放线程池执行避免卡住事件循环
    n = await asyncio.to_thread(state.library.scan)
    await asyncio.to_thread(state.library.attach_meta)
    return {"ok": True, "count": n}


@router.get("/api/favorites")
async def api_favorites(state: Runtime):
    return [s.to_dict() for s in state.library.favorite_songs()]


# ---------------- 歌单 CRUD ----------------
def _playlist_error(e: ValueError) -> HTTPException:
    return HTTPException(status_code=400, detail=str(e))


@router.post("/api/playlists")
async def api_playlist_create(state: Runtime, request: Request):
    """新建歌单（body: {name}）；已存在时视为幂等成功"""
    body = await request.json()
    try:
        name = state.library.create_playlist(body.get("name", ""))
    except ValueError as e:
        raise _playlist_error(e)
    return {"ok": True, "name": name, "playlists": state.library.playlists()}


@router.delete("/api/playlists/{name}")
async def api_playlist_delete(state: Runtime, name: str):
    if not state.library.delete_playlist(name):
        raise HTTPException(status_code=404, detail=f"没有歌单 {name}")
    log.info(f"已删除歌单「{name}」")
    return {"ok": True, "playlists": state.library.playlists()}


@router.get("/api/playlists/{name}")
async def api_playlist_songs(state: Runtime, name: str):
    if not state.library.has_playlist(name):
        raise HTTPException(status_code=404, detail=f"没有歌单 {name}")
    songs = state.library.playlist_songs(name)
    return {
        "name": name,
        "total": len(songs),
        "songs": [s.to_dict() for s in songs],
    }


@router.post("/api/playlists/{name}/songs")
async def api_playlist_add(state: Runtime, name: str, request: Request):
    """往歌单里加歌（body: {song: 相对路径或歌名}）；歌单不存在会自动新建"""
    body = await request.json()
    song = (body.get("song") or "").strip()
    if not song:
        raise HTTPException(status_code=400, detail="缺少 song")
    try:
        real, added = state.library.add_to_playlist(name, song)
    except ValueError as e:
        raise _playlist_error(e)
    songs = state.library.playlist_songs(real)
    if added:
        log.info(f"已把 {song} 加入歌单「{real}」")
    return {
        "ok": True,
        "name": real,
        "added": added,
        "count": len(songs),
        "playlists": state.library.playlists(),
    }


@router.post("/api/playlists/{name}/remove")
async def api_playlist_remove(state: Runtime, name: str, request: Request):
    """从歌单里移除一首（body: {song}）。用 POST 而非 DELETE，避免带 body 的 DELETE"""
    body = await request.json()
    song = (body.get("song") or "").strip()
    if not song:
        raise HTTPException(status_code=400, detail="缺少 song")
    ok = state.library.remove_from_playlist(name, song)
    return {
        "ok": ok,
        "name": name,
        "count": len(state.library.playlist_songs(name)),
        "playlists": state.library.playlists(),
    }
