"""Local Responses API fixture. Answer with the actual colors in the newest user message."""

import base64
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO
import json

from PIL import Image


class Colors(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path != "/v1/responses":
            self.send_error(404)
            return
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        turn = next(m for m in reversed(request["input"]) if m.get("role") == "user")
        colors = []
        for part in turn["content"]:
            if part["type"] == "input_image":
                _, encoded = part["image_url"].split(",", 1)
                with Image.open(BytesIO(base64.b64decode(encoded, validate=True))) as photo:
                    colors.append("#%02x%02x%02x" % photo.convert("RGB").getpixel((0, 0)))
        answer = " ".join(colors) or "no images"
        msg = dict(type="message", id="msg_1", role="assistant", status="completed",
                   content=[dict(type="output_text", text=answer, annotations=[])])
        events = [dict(type="response.created", response=dict(id="resp_1")),
                  dict(type="response.output_item.done", output_index=0, item=msg),
                  dict(type="response.completed", response=dict(id="resp_1", status="completed", output=[msg],
                       usage=dict(input_tokens=1, output_tokens=1, total_tokens=2)))]
        body = "".join("data: " + json.dumps(event) + "\n\n" for event in events).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    for color in ("red", "blue"):
        Image.new("RGB", (32, 32), color).save(color + ".png")
    HTTPServer(("127.0.0.1", 18083), Colors).serve_forever()
