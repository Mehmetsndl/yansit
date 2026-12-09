"""scrcpy indirme yolunu arayüz açmadan dener (CI'da Windows ve Linux'ta çalışır)."""
import io, json, os, re, sys, tarfile, zipfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import yansit as y

print("Platform:", sys.platform, "| beklenen dosya:", y.scrcpy_asset_name("v5.0.1"))
print("SSL denemeleri:", ["varsayılan" if c is None else "yedek" for c in y._ssl_contexts()])

# 1) API ile son sürüm (CI'da token yok, istek sınırına takılırsa yedek yola düşülür)
tag = None
try:
    with y.https_open(f"https://api.github.com/repos/{y.SCRCPY_REPO}/releases/latest", 30) as r:
        rel = json.load(r)
    tag = rel["tag_name"]
    asset = next(a for a in rel["assets"] if re.match(y.scrcpy_asset_pattern(), a["name"]))
    name, url = asset["name"], asset["browser_download_url"]
    print("API:", tag, name)
except Exception as e:
    print("API kullanılamadı:", y.explain_net_error(e))
# 2) yedek yol: sürüm sayfası yönlendirmesi; 3) bilinen sürüm
page_tag = None
try:
    with y.https_open(f"https://github.com/{y.SCRCPY_REPO}/releases/latest", 30) as r:
        m = re.search(r"/releases/tag/([^/?#]+)", r.geturl())
    page_tag = m.group(1) if m else None
    print("Sürüm sayfası:", page_tag)
except Exception as e:
    print("Sürüm sayfası açılamadı:", y.explain_net_error(e))
if os.environ.get("CI") and tag and page_tag:
    assert tag == page_tag, f"API ({tag}) ile sürüm sayfası ({page_tag}) farklı"
if not tag:
    tag = page_tag or y.SCRCPY_FALLBACK_TAG
    name = y.scrcpy_asset_name(tag)
    url = f"https://github.com/{y.SCRCPY_REPO}/releases/download/{tag}/{name}"
# 3) indir ve içinde scrcpy olduğunu doğrula
with y.https_open(url, 180) as r:
    data = r.read()
print(f"İndirildi: {name} ({len(data) // 1024} KB)")
exe = "scrcpy.exe" if y.IS_WIN else "scrcpy"
if name.endswith(".zip"):
    names = zipfile.ZipFile(io.BytesIO(data)).namelist()
else:
    names = tarfile.open(fileobj=io.BytesIO(data), mode="r:*").getnames()
assert any(n.endswith("/" + exe) or n == exe for n in names), f"{exe} arşivde yok"
assert any(os.path.basename(n) in ("adb", "adb.exe") for n in names), "adb arşivde yok"
print(f"TAMAM: {exe} ve adb arşivde var")
