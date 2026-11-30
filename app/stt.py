"""Stub for the media proxy (/admin/api/media/{id}): the full app downloads the
file from Meta by media id."""


class AudioTooLong(Exception):
    pass


async def download_media(media_id: str, max_bytes: int) -> tuple[bytes, str]:
    raise RuntimeError("media download is not part of this repo")
