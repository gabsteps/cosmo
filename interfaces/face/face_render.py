"""
Rosto do Cosmo (F3.12): desenho com numpy e saída para o framebuffer.

Desenha num buffer BGRX do tamanho da tela (fundo preto) só as regiões
que mudaram, com bordas suavizadas por distância com sinal (SDF) de um
retângulo de cantos arredondados. A saída copia essas regiões para o
/dev/fb0 (mmap), sem X/Wayland e sem SDL.
"""

import fcntl
import math
import mmap
import os
import struct
from collections import OrderedDict
from pathlib import Path

import numpy as np


DEFAULT_COLOR_RGB = (120, 225, 255)

# ioctl do framebuffer (linux/fb.h)
FBIOGET_VSCREENINFO = 0x4600

# Formas prontas guardadas (cada olho ~200 KB).
SPRITE_CACHE_SIZE = 48


class FaceRenderer:

    def __init__(
        self,
        width: int,
        height: int,
        color_rgb=DEFAULT_COLOR_RGB
    ):

        self.width = int(width)
        self.height = int(height)

        r, g, b = (int(c) for c in color_rgb)
        self.color = np.array(
            (b, g, r, 0),
            dtype=np.float32
        )

        self.frame = np.zeros(
            (self.height, self.width, 4),
            dtype=np.uint8
        )

        unit = min(self.height, self.width * 0.6)

        self.eye_w = 0.30 * unit
        self.eye_h = 0.34 * unit
        self.eye_r = 0.085 * unit
        self.eye_dx = 0.15 * self.width
        self.eye_cy = 0.44 * self.height
        self.mouth_w = 0.12 * unit
        self.mouth_h = 0.016 * unit
        self.mouth_open_h = 0.075 * unit
        self.mouth_cy = 0.73 * self.height

        self._prev_rects: list = []
        self._prev_key = None
        self._cache = OrderedDict()

    # ------------------------------------------------------------------
    # Layout
    # ------------------------------------------------------------------

    def shapes(
        self,
        pose: dict
    ) -> list:

        """
        Lista de formas (cx, cy, w, h, raio, lid_top, lid_bot, tilt,
        brilho, arco) para a pose.
        """

        H = self.height
        gx = pose["gx"] * H
        gy = (pose["gy"] + pose.get("yoff", 0.0)) * H
        bright = max(0.0, min(1.0, pose["bright"]))

        w = self.eye_w * pose["sw"]
        h = max(2.0, self.eye_h * pose["sh"])
        r = self.eye_r * min(pose["sw"], 1.2)
        arc = max(0.0, min(1.0, pose.get("arc", 0.0)))
        asym = pose.get("asym", 0.0)

        result = []

        for side in (-1.0, 1.0):

            # Curioso: o olho direito cresce e o esquerdo encolhe.
            scale = 1.0 + side * asym

            result.append(
                (
                    self.width / 2 + side * self.eye_dx + gx,
                    self.eye_cy + gy,
                    w * (1.0 + side * asym * 0.3),
                    max(2.0, h * scale),
                    r,
                    pose["lid_top"],
                    pose["lid_bot"],
                    # Pálpebras espelhadas (inclinação para fora).
                    -side * pose["tilt"],
                    bright,
                    arc,
                )
            )

        mouth_alpha = bright * max(0.0, min(1.0, pose["mouth_vis"]))

        if mouth_alpha > 0.01:

            m = max(0.0, min(1.0, pose["mouth"]))
            mh = self.mouth_h + (self.mouth_open_h - self.mouth_h) * m

            result.append(
                (
                    self.width / 2 + gx * 0.5,
                    self.mouth_cy + gy * 0.6,
                    self.mouth_w * (1.0 - 0.25 * m),
                    mh,
                    mh / 2,
                    0.0,
                    0.0,
                    0.0,
                    mouth_alpha * (0.55 + 0.45 * m),
                    0.0,
                )
            )

        return result

    # ------------------------------------------------------------------
    # Desenho
    # ------------------------------------------------------------------

    def _sprite(
        self,
        key: tuple
    ) -> np.ndarray:

        """
        Forma colorida (uint8, BGRX) para a chave quantizada; guardada num
        cache pequeno (olhar em volta, pensar e respirar só movem a
        forma, sem redesenhar).
        """

        sprite = self._cache.get(key)

        if sprite is not None:
            self._cache.move_to_end(key)
            return sprite

        w = key[0] / 2
        h = key[1] / 2
        r = key[2] / 2
        lid_top = key[3] / 200
        lid_bot = key[4] / 200
        tilt = key[5] / 200
        bright = key[6] / 128
        arc = key[7] / 100

        sw = int(math.ceil(w)) + 4
        sh = int(math.ceil(h)) + 4

        xs = np.arange(sw, dtype=np.float32)[None, :] + (0.5 - sw / 2)
        ys = np.arange(sh, dtype=np.float32)[:, None] + (0.5 - sh / 2)

        hw = w / 2
        hh = h / 2
        r = max(0.5, min(r, hw, hh))

        qx = np.abs(xs) - (hw - r)
        qy = np.abs(ys) - (hh - r)

        dist = (
            np.hypot(np.maximum(qx, 0.0), np.maximum(qy, 0.0))
            + np.minimum(np.maximum(qx, qy), 0.0)
            - r
        )

        alpha = np.clip(0.5 - dist, 0.0, 1.0)

        if lid_top > 0.001 or abs(tilt) > 0.001:
            top = -hh + lid_top * h + tilt * xs
            alpha *= np.clip(ys - top + 0.5, 0.0, 1.0)

        if lid_bot > 0.001:
            bottom = hh - lid_bot * h
            alpha *= np.clip(bottom - ys + 0.5, 0.0, 1.0)

        if arc > 0.001:
            # Feliz "^": faixa curva, com as pontas caídas.
            curve = -hh + arc * 0.5 * h * (xs / max(hw, 1.0)) ** 2
            alpha *= np.clip(ys - curve + 0.5, 0.0, 1.0)
            alpha *= np.clip(curve + h * (1.0 - 0.64 * arc) - ys + 0.5, 0.0, 1.0)

        sprite = (
            alpha[..., None] * (self.color * bright)
        ).astype(np.uint8)

        self._cache[key] = sprite

        if len(self._cache) > SPRITE_CACHE_SIZE:
            self._cache.popitem(last=False)

        return sprite

    def _place(
        self,
        shape
    ):

        """Região na tela (recortada) e a forma; None se invisível."""

        cx, cy, w, h, r, lid_top, lid_bot, tilt, bright, arc = shape

        if bright <= 0.004:
            return None

        key = (
            round(w * 2),
            round(h * 2),
            round(r * 2),
            round(lid_top * 200),
            round(lid_bot * 200),
            round(tilt * 200),
            round(min(1.0, bright) * 128),
            round(arc * 100),
        )

        sprite = self._sprite(key)

        sh, sw = sprite.shape[:2]

        x0 = int(round(cx - sw / 2))
        y0 = int(round(cy - sh / 2))

        cx0 = max(0, x0)
        cy0 = max(0, y0)
        cx1 = min(self.width, x0 + sw)
        cy1 = min(self.height, y0 + sh)

        if cx1 <= cx0 or cy1 <= cy0:
            return None

        return (
            (cx0, cy0, cx1, cy1),
            sprite[cy0 - y0:cy1 - y0, cx0 - x0:cx1 - x0],
            (x0, y0) + key,
        )

    def render(
        self,
        pose: dict
    ) -> list:

        """
        Atualiza self.frame e devolve as regiões alteradas
        [(x0, y0, x1, y1), ...]. Quadro igual ao anterior: lista vazia.
        """

        placed = [
            self._place(shape)
            for shape in self.shapes(pose)
        ]

        placed = [item for item in placed if item is not None]

        key = tuple(item[2] for item in placed)

        if key == self._prev_key:
            return []

        self._prev_key = key

        rects = [item[0] for item in placed]

        dirty = self._prev_rects + rects

        for x0, y0, x1, y1 in dirty:
            self.frame[y0:y1, x0:x1] = 0

        for (x0, y0, x1, y1), sprite, _ in placed:
            region = self.frame[y0:y1, x0:x1]
            np.maximum(region, sprite, out=region)

        self._prev_rects = rects

        return dirty

    def clear(self) -> None:

        self.frame[:] = 0
        self._prev_rects = []
        self._prev_key = None


class FramebufferOutput:

    """
    Saída no /dev/fb0 (32 bits por pixel). Guarda o conteúdo da tela na
    abertura e o devolve no fechamento (console de texto).
    """

    def __init__(
        self,
        device: str = "/dev/fb0"
    ):

        self.device = device

        name = Path(device).name
        sysfs = Path("/sys/class/graphics") / name

        self.fd = os.open(
            device,
            os.O_RDWR
        )

        try:

            var = bytearray(160)
            fcntl.ioctl(self.fd, FBIOGET_VSCREENINFO, var)

            (
                xres, yres, _xv, _yv, _xo, _yo, bpp, _gray,
                red_offset, _rl, _rm,
                green_offset, _gl, _gm,
                blue_offset, _bl, _bm,
            ) = struct.unpack_from("17I", var)

            if bpp != 32:
                raise RuntimeError(
                    f"framebuffer com {bpp} bits por pixel (só 32)"
                )

            try:
                stride = int((sysfs / "stride").read_text().strip())

            except OSError:
                stride = xres * 4

            self.width = xres
            self.height = yres

            # Ordem dos canais na memória (little endian).
            order = {
                red_offset // 8: 2,
                green_offset // 8: 1,
                blue_offset // 8: 0,
            }

            self.swap = [order.get(i, 3) for i in range(4)] != [0, 1, 2, 3]
            self.channel_map = [order.get(i, 3) for i in range(4)]

            self.mm = mmap.mmap(
                self.fd,
                stride * yres,
                mmap.MAP_SHARED,
                mmap.PROT_READ | mmap.PROT_WRITE
            )

        except Exception:
            os.close(self.fd)
            raise

        self.view = np.ndarray(
            (yres, stride // 4, 4),
            dtype=np.uint8,
            buffer=self.mm
        )[:, :xres]

        self.saved = self.view.copy()

    def flush(
        self,
        frame: np.ndarray,
        rects=None
    ) -> None:

        if rects is None:
            rects = [(0, 0, self.width, self.height)]

        for x0, y0, x1, y1 in rects:

            src = frame[y0:y1, x0:x1]

            if self.swap:
                src = src[..., self.channel_map]

            self.view[y0:y1, x0:x1] = src

    def close(
        self,
        restore: bool = True
    ) -> None:

        try:

            if restore:
                self.view[:] = self.saved

            del self.view
            self.mm.close()

        finally:
            os.close(self.fd)


class BufferOutput:

    """Saída em memória (testes e capturas, sem tela)."""

    def __init__(
        self,
        width: int = 1366,
        height: int = 768
    ):

        self.width = width
        self.height = height
        self.flushes = 0
        self.closed = False

    def flush(
        self,
        frame,
        rects=None
    ) -> None:

        self.flushes += 1

    def close(
        self,
        restore: bool = True
    ) -> None:

        self.closed = True
