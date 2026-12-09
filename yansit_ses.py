# -*- coding: utf-8 -*-
"""
Yansıt ses iyileştirme: mikrofon kayıtlarını kayıttan sonra işler.

- Uğultu/rüzgâr kesme (yüksek geçiren filtre)
- Arka plan gürültüsü temizleme (spektral kapı: gürültü kaydın kendisinden ölçülür)
- Profile göre ton ayarı (EQ)
- Ses seviyesi dengeleme (sıkıştırıcı) + standart yüksekliğe getirme + sınırlayıcı

Sadece numpy ve soundfile kullanır; uzun kayıtları parça parça işler.
"""
import os
import tempfile

import numpy as np

try:
    import soundfile as sf
except Exception:          # soundfile yoksa sadece wav yazılabilir
    sf = None

SR_DEFAULT = 48000
NFFT, HOP = 1024, 256
WIN = np.hanning(NFFT + 1)[:-1].astype(np.float32)
CHUNK_S, CTX_S = 20.0, 0.5            # parça uzunluğu ve kenar bağlamı (sn)

# Gürültü temizleme gücü → (eşik katsayısı, en düşük kazanç)
NR_LEVELS = {"Kapalı": None, "Hafif": (1.6, 0.30), "Orta": (2.2, 0.16), "Güçlü": (3.2, 0.07)}

# Profiller: Android mikrofon kaynağı + bilgisayarda yapılacak işlemler
PROFILES = {
    "Doğal": dict(src="mic", nr="Kapalı", eq="duz", comp=False, norm=False, mono=False,
                  desc="Telefonun mikrofonu olduğu gibi; hiçbir işlem yapılmaz."),
    "Gürültüsüz konuşma": dict(src="mic-voice-communication", nr="Güçlü", eq="konusma", comp=True, norm=True,
                               mono=True, desc="Arka plan gürültüsünü ve yankıyı temizler. Toplantı, ders, sesli not."),
    "Podcast": dict(src="mic", nr="Orta", eq="podcast", comp=True, norm=True, mono=True,
                    desc="Dolgun, sıcak ve net ses; gürültü temizlenir, seviye dengelenir."),
    "Video çekimi": dict(src="mic-camcorder", nr="Hafif", eq="video", comp=False, norm=True, mono=False,
                         desc="Dış mekân ve vlog: rüzgâr ve uğultu kesilir, hafif temizlik."),
    "Müzik": dict(src="mic-unprocessed", nr="Kapalı", eq="muzik", comp=False, norm=True, mono=False,
                  desc="Şarkı ve enstrüman: işlenmemiş doğal ses, sadece seviye ayarı."),
}

FORMATS = {   # uzantı → soundfile ayarları
    "mp3": dict(format="MP3", subtype="MPEG_LAYER_III"),
    "wav": dict(format="WAV", subtype="PCM_16"),
    "flac": dict(format="FLAC", subtype="PCM_16"),
    "opus": dict(format="OGG", subtype="OPUS"),
}


# ----------------------------------------------------------------- EQ eğrileri (dB, frekansa göre)
def _bell(f, f0, db, bw_oct):
    with np.errstate(divide="ignore"):
        x = np.log2(np.maximum(f, 1.0) / f0) / bw_oct
    return db * np.exp(-0.5 * x * x)


def _low_shelf(f, fc, db):
    return db / (1.0 + (np.maximum(f, 1.0) / fc) ** 2)


def _high_shelf(f, fc, db):
    return db / (1.0 + (fc / np.maximum(f, 1.0)) ** 2)


def _highpass_gain(f, fc, order=4):
    r = (np.maximum(f, 1.0) / fc) ** order
    return np.sqrt(r / (1.0 + r))          # doğrusal kazanç


def eq_curve(name, sr):
    """Her FFT kutusu için doğrusal kazanç."""
    f = np.fft.rfftfreq(NFFT, 1.0 / sr)
    if name == "duz":
        return np.ones_like(f, dtype=np.float32)
    db = np.zeros_like(f)
    hp = 1.0
    if name == "konusma":
        hp = _highpass_gain(f, 90)
        db += _bell(f, 220, -1.5, 1.0) + _bell(f, 3000, 3.0, 1.2) + _high_shelf(f, 12000, -2.0)
    elif name == "podcast":
        hp = _highpass_gain(f, 70)
        db += _low_shelf(f, 150, 3.0) + _bell(f, 400, -2.5, 1.0) + _bell(f, 4000, 3.0, 1.0) \
            + _high_shelf(f, 10000, 2.0)
    elif name == "video":
        hp = _highpass_gain(f, 110, order=6)
        db += _bell(f, 2500, 1.5, 1.5)
    elif name == "muzik":
        hp = _highpass_gain(f, 30, order=2)
    return (hp * 10 ** (db / 20)).astype(np.float32)


# ----------------------------------------------------------------- STFT
def _stft(x):
    n = 1 + max(0, (len(x) - NFFT) // HOP)
    idx = np.arange(NFFT)[None, :] + HOP * np.arange(n)[:, None]
    return np.fft.rfft(x[idx] * WIN, axis=1)


def _istft(spec, length):
    frames = np.fft.irfft(spec, n=NFFT, axis=1).astype(np.float32) * WIN
    out = np.zeros(length + NFFT, np.float32)
    norm = np.zeros(length + NFFT, np.float32)
    w2 = WIN * WIN
    for i in range(frames.shape[0]):     # örtüşmeli toplama
        s = i * HOP
        out[s:s + NFFT] += frames[i]
        norm[s:s + NFFT] += w2
    norm[norm < 1e-6] = 1.0
    return (out / norm)[:length]


def _smooth2d(g, t=3, fk=3):
    """Kazanç maskesini zamanda ve frekansta yumuşat (cızırtı/“müzikal gürültü” azalır)."""
    if t > 1:
        k = np.ones(t, np.float32) / t
        g = np.apply_along_axis(lambda v: np.convolve(v, k, mode="same"), 0, g)
    if fk > 1:
        k = np.ones(fk, np.float32) / fk
        g = np.apply_along_axis(lambda v: np.convolve(v, k, mode="same"), 1, g)
    return g


def estimate_noise(read_block, total, sr):
    """Kaydın tamamından örnek kareler alıp her frekans için gürültü tabanını bul."""
    mags = []
    step = max(1, int(total / (sr * 60)))          # en fazla ~60 parça örnekle
    pos = 0
    while pos < total and len(mags) < 400:
        x = read_block(pos, int(sr))                # 1 sn
        if len(x) >= NFFT:
            mags.append(np.abs(_stft(x)))
        pos += int(sr) * step
    if not mags:
        return None
    m = np.concatenate(mags, axis=0)
    return np.percentile(m, 15, axis=0).astype(np.float32) + 1e-9


def process_mono(x, sr, eqg, noise, nr):
    """Tek kanal, bağlamlı bir parçayı işle."""
    if len(x) < NFFT:
        return x
    spec = _stft(x)
    mag = np.abs(spec) + 1e-9
    gain = np.broadcast_to(eqg, mag.shape).copy()
    if nr and noise is not None:
        k, floor = nr
        g = np.clip(1.0 - (k * noise[None, :]) / mag, floor, 1.0)
        gain *= _smooth2d(g)
    return _istft(spec * gain, len(x))


def _compress(x, sr, thr_db=-24.0, ratio=3.0):
    """Basit RMS sıkıştırıcı: yüksek sesleri bastırır, kısıkları öne çıkarır."""
    hop = int(sr * 0.01)
    n = len(x) // hop
    if n < 3:
        return x
    rms = np.sqrt(np.mean(x[:n * hop].reshape(n, hop) ** 2, axis=1) + 1e-12)
    db = 20 * np.log10(rms)
    over = np.maximum(db - thr_db, 0.0)
    red = -over * (1 - 1 / ratio)
    k = np.ones(8) / 8                             # ~80 ms yumuşatma
    red = np.convolve(red, k, mode="same")
    g = 10 ** (red / 20)
    gs = np.interp(np.arange(len(x)), np.arange(n) * hop + hop / 2, g).astype(np.float32)
    return x * gs


def _speech_rms(y):
    """Sessiz kısımları saymadan ortalama seviye (dBFS)."""
    hop = 4800
    n = len(y) // hop
    if n == 0:
        return -90.0
    r = np.sqrt(np.mean(y[:n * hop].reshape(n, -1) ** 2, axis=1) + 1e-12)
    loud = np.sort(r)[n // 2:]                     # yüksek yarı
    return float(20 * np.log10(np.mean(loud) + 1e-12))


def _limit(y, ceiling=0.89):
    """Yumuşak sınırlayıcı: tepe -1 dBFS civarında, bozulma olmadan."""
    a = np.abs(y)
    over = a > ceiling * 0.8
    if np.any(over):
        knee = ceiling * 0.8
        y = np.where(over, np.sign(y) * (knee + (ceiling - knee) * np.tanh((a - knee) / (ceiling - knee))), y)
    return y


def process_file(src, dst, fmt="mp3", profile="Gürültüsüz konuşma", nr_level=None, progress=None):
    """src (wav) → dst. Profil ve gürültü gücüne göre işler. Yazılan dosya yolunu döndürür."""
    p = PROFILES.get(profile, PROFILES["Doğal"])
    nr = NR_LEVELS.get(nr_level or p["nr"])
    fmt = fmt if fmt in FORMATS else "wav"
    if sf is None and fmt != "wav":
        fmt = "wav"
        dst = os.path.splitext(dst)[0] + ".wav"
    info = _read_info(src)
    sr, ch, total = info
    out_ch = 1 if p["mono"] else ch

    def read_block(start, frames):
        return _read(src, start, frames, mono=True)

    eqg = eq_curve(p["eq"], sr)
    noise = estimate_noise(read_block, total, sr) if nr else None

    # 1. geçiş: parça parça işle → geçici float dosya
    tmp = tempfile.NamedTemporaryFile(suffix=".f32", delete=False)
    tmp.close()
    chunk, ctx = int(CHUNK_S * sr), int(CTX_S * sr)
    mm = np.memmap(tmp.name, dtype=np.float32, mode="w+", shape=(max(total, 1), out_ch))
    pos = 0
    while pos < total:
        a = max(0, pos - ctx)
        b = min(total, pos + chunk + ctx)
        blk = _read(src, a, b - a, mono=(out_ch == 1))
        if blk.ndim == 1:
            blk = blk[:, None]
        res = np.stack([process_mono(blk[:, c], sr, eqg, noise, nr) for c in range(blk.shape[1])], axis=1)
        if p["comp"]:
            res = np.stack([_compress(res[:, c], sr) for c in range(res.shape[1])], axis=1)
        s0, s1 = pos - a, pos - a + min(chunk, total - pos)
        mm[pos:pos + (s1 - s0)] = res[s0:s1, :out_ch]
        pos += chunk
        if progress:
            progress(0.8 * min(1.0, pos / max(total, 1)))
    mm.flush()

    # 2. geçiş: standart yüksekliğe getir (-18 dBFS konuşma seviyesi), sınırla, kaydet
    gain = 1.0
    if p["norm"]:
        level = _speech_rms(np.asarray(mm[:, 0]))
        gain = float(np.clip(10 ** ((-18.0 - level) / 20), 0.1, 12.0))
    kw = FORMATS[fmt]
    with sf.SoundFile(dst, "w", samplerate=sr, channels=out_ch, **kw) if sf else _WavWriter(dst, sr, out_ch) as w:
        pos = 0
        while pos < total:
            y = np.asarray(mm[pos:pos + chunk]) * gain
            w.write(_limit(y).astype(np.float32))
            pos += chunk
            if progress:
                progress(0.8 + 0.2 * min(1.0, pos / max(total, 1)))
    del mm
    try:
        os.remove(tmp.name)
    except OSError:
        pass
    return dst


# ----------------------------------------------------------------- okuma/yazma yardımcıları
def repair_wav(path):
    """Kayıt zorla kesildiyse RIFF/data boyutları 0 ya da yanlış kalabilir: dosya boyutuna göre düzelt."""
    import struct
    size = os.path.getsize(path)
    with open(path, "r+b") as f:
        head = f.read(12)
        if len(head) < 12 or head[:4] != b"RIFF" or head[8:12] != b"WAVE":
            return False
        pos = 12
        while pos + 8 <= size:
            f.seek(pos)
            cid, clen = struct.unpack("<4sI", f.read(8))
            if cid == b"data":
                real = size - (pos + 8)
                if clen != real:
                    f.seek(pos + 4)
                    f.write(struct.pack("<I", real))
                    f.seek(4)
                    f.write(struct.pack("<I", size - 8))
                    return True
                return False
            pos += 8 + clen + (clen & 1)
    return False



def _read_info(path):
    if sf:
        i = sf.info(path)
        return i.samplerate, i.channels, i.frames
    import wave
    with wave.open(path) as w:
        return w.getframerate(), w.getnchannels(), w.getnframes()


def _read(path, start, frames, mono=True):
    if sf:
        x, _ = sf.read(path, start=start, frames=frames, dtype="float32", always_2d=True)
    else:
        import wave
        with wave.open(path) as w:
            w.setpos(start)
            raw = w.readframes(frames)
            ch = w.getnchannels()
        x = np.frombuffer(raw, "<i2").astype(np.float32).reshape(-1, ch) / 32768.0
    return x.mean(axis=1) if mono else x


class _WavWriter:
    def __init__(self, path, sr, ch):
        import wave
        self.w = wave.open(path, "wb")
        self.w.setnchannels(ch)
        self.w.setsampwidth(2)
        self.w.setframerate(sr)

    def write(self, y):
        self.w.writeframes((np.clip(y, -1, 1) * 32767).astype("<i2").tobytes())

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.w.close()
