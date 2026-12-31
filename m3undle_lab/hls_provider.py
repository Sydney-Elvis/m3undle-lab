"""A small M3U provider whose movie is an HLS playlist, which the provider simulator can't serve."""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from agent.container import get_docker_gateway

_MEDIA = Path(__file__).resolve().parents[1] / "fixtures" / "media" / "clean-relay-loop-long.ts"
_SECRET = "hls-user/hls-secret"  # lab-only


class HlsMovieProvider:
    MOVIE = "Lab HLS Movie"
    CHANNEL = "Lab HLS Provider Channel"
    SEGMENTS = 3
    #: The provider's own credentials. They must never reach a viewer.
    SECRET = _SECRET

    def __init__(self, port: int) -> None:
        gateway = get_docker_gateway("m3undle-lab_media")
        self.address = f"http://{gateway or '127.0.0.1'}:{port}"
        self.playlist_url = f"{self.address}/playlist.m3u"
        self.requests: list[str] = []
        self.media = _MEDIA.read_bytes()[: 188 * 4000]
        provider = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                provider.requests.append(self.path)
                body, content_type = provider._answer(self.path)
                self.send_response(200 if body else 404)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: object) -> None:
                pass

        self._server = ThreadingHTTPServer(("0.0.0.0" if gateway else "127.0.0.1", port), Handler)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def segment(self, index: int) -> bytes:
        size = 188 * 1000
        return self.media[index * size : (index + 1) * size]

    def _answer(self, path: str) -> tuple[bytes, str]:
        movie = f"/movie/{_SECRET}"
        playlist = "application/vnd.apple.mpegurl"
        if path == "/playlist.m3u":
            return (
                "#EXTM3U\n"
                f'#EXTINF:-1 tvg-id="lab.hls" group-title="Lab HLS News",{self.CHANNEL}\n{self.address}/live/{_SECRET}/1.ts\n'
                f'#EXTINF:-1 group-title="Lab HLS Movies",{self.MOVIE}\n{self.address}{movie}/2.m3u8\n'
            ).encode(), "audio/x-mpegurl"
        if path == f"{movie}/2.m3u8":  # a main playlist, so M3Undle has to follow two levels
            return b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360\nmedia/index.m3u8\n", playlist
        if path == f"{movie}/media/index.m3u8":
            lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:4", "#EXT-X-PLAYLIST-TYPE:VOD"]
            for index in range(self.SEGMENTS):
                lines += ["#EXTINF:4.0,", f"part{index}.ts"]
            return "\n".join([*lines, "#EXT-X-ENDLIST", ""]).encode(), playlist
        for index in range(self.SEGMENTS):
            if path == f"{movie}/media/part{index}.ts":
                return self.segment(index), "video/mp2t"
        if path == f"/live/{_SECRET}/1.ts":
            return self.media, "video/mp2t"
        return b"", "text/plain"

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
