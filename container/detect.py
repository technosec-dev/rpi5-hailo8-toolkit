"""Object detection on the Hailo-8 with YOLOX, served as an MJPEG stream.

Frames come from a camera, a video file or a still image (DETECT_SOURCE). Each
frame is letterboxed to the network input, run on the Hailo-8 through HailoRT,
annotated with the detected boxes and served at http://<board>:<port>/.

The YOLOX HEF from the Hailo Model Zoo runs NMS inside HailoRT, so the output is
already a list of boxes per COCO class, each [ymin, xmin, ymax, xmax, score]
normalised to the network input.
"""

import os
import sys
import threading
import time
from http import server

import cv2
import numpy as np

COCO_CLASSES = (
    "person", "bicycle", "car", "motorcycle", "airplane", "bus", "train",
    "truck", "boat", "traffic light", "fire hydrant", "stop sign",
    "parking meter", "bench", "bird", "cat", "dog", "horse", "sheep", "cow",
    "elephant", "bear", "zebra", "giraffe", "backpack", "umbrella", "handbag",
    "tie", "suitcase", "frisbee", "skis", "snowboard", "sports ball", "kite",
    "baseball bat", "baseball glove", "skateboard", "surfboard",
    "tennis racket", "bottle", "wine glass", "cup", "fork", "knife", "spoon",
    "bowl", "banana", "apple", "sandwich", "orange", "broccoli", "carrot",
    "hot dog", "pizza", "donut", "cake", "chair", "couch", "potted plant",
    "bed", "dining table", "toilet", "tv", "laptop", "mouse", "remote",
    "keyboard", "cell phone", "microwave", "oven", "toaster", "sink",
    "refrigerator", "book", "clock", "vase", "scissors", "teddy bear",
    "hair drier", "toothbrush",
)

# The Model Zoo pads YOLOX inputs at the bottom and right with this grey.
PAD_VALUE = 114


def env_str(name, default):
    return os.environ.get(name, default)


def env_int(name, default, low, high):
    raw = os.environ.get(name)
    if raw is None:
        return default
    value = int(raw)
    if not low <= value <= high:
        raise ValueError(f"{name}={value} is outside {low}..{high}")
    return value


def env_float(name, default, low, high):
    raw = os.environ.get(name)
    if raw is None:
        return default
    value = float(raw)
    if not low <= value <= high:
        raise ValueError(f"{name}={value} is outside {low}..{high}")
    return value


def letterbox(frame, width, height):
    """Scale frame to fit width x height, keeping its aspect ratio, and pad
    the bottom and right. Returns the padded image and the scale applied."""
    h, w = frame.shape[:2]
    scale = min(width / w, height / h)
    new_w, new_h = max(1, round(w * scale)), max(1, round(h * scale))
    resized = cv2.resize(frame, (new_w, new_h), interpolation=cv2.INTER_LINEAR)
    out = np.full((height, width, 3), PAD_VALUE, dtype=np.uint8)
    out[:new_h, :new_w] = resized
    return out, scale


def to_detections(nms_by_class, width, height, scale, frame_w, frame_h,
                  min_score):
    """Turn HailoRT's NMS-by-class output into (class_id, score, x0, y0, x1,
    y1) tuples in frame pixels, dropping boxes below min_score."""
    detections = []
    for class_id, boxes in enumerate(nms_by_class):
        for box in np.asarray(boxes).reshape(-1, 5):
            ymin, xmin, ymax, xmax, score = (float(v) for v in box)
            if score < min_score:
                continue
            x0 = min(max(xmin * width / scale, 0.0), frame_w - 1)
            y0 = min(max(ymin * height / scale, 0.0), frame_h - 1)
            x1 = min(max(xmax * width / scale, 0.0), frame_w - 1)
            y1 = min(max(ymax * height / scale, 0.0), frame_h - 1)
            if x1 <= x0 or y1 <= y0:
                continue
            detections.append((class_id, score, x0, y0, x1, y1))
    detections.sort(key=lambda d: d[1], reverse=True)
    return detections


def class_name(class_id):
    if 0 <= class_id < len(COCO_CLASSES):
        return COCO_CLASSES[class_id]
    return f"class {class_id}"


def draw(frame, detections, status):
    for class_id, score, x0, y0, x1, y1 in detections:
        p0, p1 = (int(x0), int(y0)), (int(x1), int(y1))
        cv2.rectangle(frame, p0, p1, (225, 154, 1), 2)
        label = f"{class_name(class_id)} {score:.2f}"
        (tw, th), _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, 0.5, 1)
        cv2.rectangle(frame, (p0[0], max(p0[1] - th - 6, 0)),
                      (p0[0] + tw + 6, max(p0[1], th + 6)), (225, 154, 1), -1)
        cv2.putText(frame, label, (p0[0] + 3, max(p0[1] - 4, th + 2)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 255, 255), 1,
                    cv2.LINE_AA)
    cv2.putText(frame, status, (10, 24), cv2.FONT_HERSHEY_SIMPLEX, 0.6,
                (0, 0, 0), 3, cv2.LINE_AA)
    cv2.putText(frame, status, (10, 24), cv2.FONT_HERSHEY_SIMPLEX, 0.6,
                (255, 255, 255), 1, cv2.LINE_AA)
    return frame


class FrameSource:
    """A camera, a video file (looped) or a still image (repeated)."""

    def __init__(self, source):
        self.source = source
        self.still = None
        image = None
        if os.path.isfile(source):
            image = cv2.imread(source)
        if image is not None:
            self.still = image
            self.capture = None
        else:
            target = int(source) if source.isdigit() else source
            self.capture = cv2.VideoCapture(target)
            if not self.capture.isOpened():
                raise RuntimeError(f"cannot open video source {source!r}")

    def read(self):
        if self.still is not None:
            return self.still.copy()
        ok, frame = self.capture.read()
        if not ok and os.path.isfile(self.source):
            self.capture.set(cv2.CAP_PROP_POS_FRAMES, 0)
            ok, frame = self.capture.read()
        if not ok:
            raise RuntimeError(f"no frame from {self.source!r}")
        return frame


class LatestFrame:
    """The most recent annotated JPEG, shared with the HTTP handlers."""

    def __init__(self):
        self.cond = threading.Condition()
        self.jpeg = None
        self.seq = 0

    def publish(self, jpeg):
        with self.cond:
            self.jpeg = jpeg
            self.seq += 1
            self.cond.notify_all()

    def wait_newer(self, seq, timeout):
        with self.cond:
            self.cond.wait_for(lambda: self.seq != seq, timeout=timeout)
            return self.seq, self.jpeg


PAGE = b"""<!doctype html>
<html><head><meta charset="utf-8"><title>YOLOX on Hailo-8</title>
<style>body{margin:0;background:#111;display:flex;justify-content:center}
img{max-width:100vw;max-height:100vh}</style></head>
<body><img src="/stream" alt="Detections"></body></html>
"""


def make_handler(latest):
    class Handler(server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/":
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(PAGE)))
                self.end_headers()
                self.wfile.write(PAGE)
            elif self.path == "/stream":
                self.send_response(200)
                self.send_header("Content-Type",
                                 "multipart/x-mixed-replace; boundary=frame")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                seq = -1
                try:
                    while True:
                        seq, jpeg = latest.wait_newer(seq, timeout=5)
                        if jpeg is None:
                            continue
                        self.wfile.write(b"--frame\r\nContent-Type: image/jpeg"
                                         b"\r\nContent-Length: "
                                         + str(len(jpeg)).encode()
                                         + b"\r\n\r\n" + jpeg + b"\r\n")
                except (BrokenPipeError, ConnectionResetError):
                    pass
            else:
                self.send_error(404)

        def log_message(self, fmt, *args):
            pass

    return Handler


def run():
    from hailo_platform import (HEF, ConfigureParams, FormatType,
                                HailoStreamInterface, InferVStreams,
                                InputVStreamParams, OutputVStreamParams,
                                VDevice)

    source_name = env_str("DETECT_SOURCE", "/dev/video0")
    hef_path = env_str("DETECT_HEF", "/opt/models/yolox_s_leaky.hef")
    port = env_int("DETECT_PORT", 8080, 1, 65535)
    min_score = env_float("DETECT_SCORE", 0.4, 0.0, 1.0)
    jpeg_quality = env_int("DETECT_JPEG_QUALITY", 80, 10, 100)

    latest = LatestFrame()
    httpd = server.ThreadingHTTPServer(("0.0.0.0", port),
                                       make_handler(latest))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    print(f"serving on port {port}, source {source_name}, model {hef_path}",
          flush=True)

    source = FrameSource(source_name)
    hef = HEF(hef_path)
    with VDevice() as device:
        params = ConfigureParams.create_from_hef(
            hef, interface=HailoStreamInterface.PCIe)
        group = device.configure(hef, params)[0]
        input_info = hef.get_input_vstream_infos()[0]
        output_info = hef.get_output_vstream_infos()[0]
        height, width = input_info.shape[0], input_info.shape[1]
        in_params = InputVStreamParams.make(group,
                                            format_type=FormatType.UINT8)
        out_params = OutputVStreamParams.make(group,
                                              format_type=FormatType.FLOAT32)

        with InferVStreams(group, in_params, out_params) as pipeline, \
                group.activate(group.create_params()):
            fps = 0.0
            frames = 0
            window_start = time.monotonic()
            while True:
                frame = source.read()
                padded, scale = letterbox(frame, width, height)
                batch = np.expand_dims(
                    cv2.cvtColor(padded, cv2.COLOR_BGR2RGB), 0)
                started = time.monotonic()
                result = pipeline.infer({input_info.name: batch})
                infer_ms = (time.monotonic() - started) * 1000
                detections = to_detections(
                    result[output_info.name][0], width, height, scale,
                    frame.shape[1], frame.shape[0], min_score)

                frames += 1
                elapsed = time.monotonic() - window_start
                if elapsed >= 1.0:
                    fps = frames / elapsed
                    frames = 0
                    window_start = time.monotonic()
                status = (f"YOLOX-S on Hailo-8  {fps:.0f} FPS  "
                          f"inference {infer_ms:.1f} ms  "
                          f"{len(detections)} objects")
                ok, jpeg = cv2.imencode(
                    ".jpg", draw(frame, detections, status),
                    [cv2.IMWRITE_JPEG_QUALITY, jpeg_quality])
                if ok:
                    latest.publish(jpeg.tobytes())


if __name__ == "__main__":
    try:
        run()
    except KeyboardInterrupt:
        sys.exit(0)
