"""Ses iyileştirme testi: gürültülü sentetik konuşmada gürültü azalmalı, ses bozulmamalı."""
import os, sys, tempfile
import numpy as np
import soundfile as sf
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import yansit_ses as ys

sr, dur = 48000, 12
t = np.arange(sr * dur) / sr
rng = np.random.default_rng(1)
ph = 2 * np.pi * np.cumsum(140 * (1 + 0.08 * np.sin(2 * np.pi * 0.7 * t))) / sr
speech = sum((0.5 / k) * np.sin(k * ph) for k in range(1, 25))
gate = ((t % 2) < 1.2).astype(float) * (np.sin(2 * np.pi * 4 * t) > -0.2)
x = 0.25 * speech * gate + np.convolve(rng.normal(0, 1, len(t)), np.ones(8) / 8, "same") * 0.03 \
    + 0.02 * np.sin(2 * np.pi * 50 * t)
d = tempfile.mkdtemp()
src = os.path.join(d, "ham.wav")
sf.write(src, np.stack([x, x], 1).astype(np.float32), sr, subtype="PCM_16")
quiet = ((t % 2) > 1.4) & ((t % 2) < 1.9)
loud = gate.astype(bool)
db = lambda v: 20 * np.log10(np.sqrt(np.mean(v ** 2)) + 1e-12)
base = db(x[loud]) - db(x[quiet])
for prof, need in (("Gürültüsüz konuşma", 12), ("Podcast", 6), ("Doğal", -0.5)):
    for fmt in ("mp3", "wav", "flac", "opus"):
        out = ys.process_file(src, os.path.join(d, f"o.{fmt}"), fmt, prof)
        assert abs(sf.info(out).duration - dur) < 0.2, f"{prof}/{fmt}: süre bozuldu"
    y, _ = sf.read(os.path.join(d, "o.wav"), always_2d=True)
    y = y[:len(x), 0]
    gain = (db(y[loud]) - db(y[quiet])) - base
    assert np.max(np.abs(y)) < 0.99, f"{prof}: taşma var"
    assert gain >= need, f"{prof}: gürültü yeterince azalmadı ({gain:.1f} dB < {need} dB)"
    print(f"TAMAM {prof}: konuşma/gürültü farkı +{gain:.1f} dB, tüm biçimler yazıldı")
