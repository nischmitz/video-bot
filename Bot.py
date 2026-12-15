#!/usr/bin/env python3
"""Robô de vídeos de games v0.1 - gera 1 vídeo vertical completo (1080x1920).

Fluxo: tendência (Wikimedia) -> fatos (Wikipédia) -> roteiro (GitHub Models)
-> voz (Kokoro, Apache-2.0) -> animações (Pillow) -> música gerada por código
-> MP4 + miniatura + metadata.json. Nenhuma credencial é gravada em arquivo.
"""
import os, re, json, math, time, random, subprocess, datetime as dt
import urllib.request, urllib.parse, urllib.error
import numpy as np
import soundfile as sf
from functools import lru_cache
from PIL import Image, ImageDraw, ImageFont

W, H, FPS = 1080, 1920, 30
OUT, WORK, ASSETS, MODELS = "out", "out/work", "assets", "models"
UA = "video-bot/0.1 (https://github.com/nischmitz/video-bot)"
MODEL = os.environ.get("LLM_MODEL", "openai/gpt-4.1-mini")
VOICE = os.environ.get("VOICE", "pm_alex")
N_ITEMS = int(os.environ.get("ITEMS", "5"))
FORCE_GAME = os.environ.get("GAME", "auto").strip()

# paleta: (fundo escuro, cor viva, destaque). Só nomes em texto: sem logos nem arte dos jogos.
GAMES = {
    "Minecraft": dict(wiki="Minecraft", pal=((14, 46, 30), (70, 170, 80), (255, 214, 64))),
    "Fortnite": dict(wiki="Fortnite", pal=((22, 16, 66), (110, 70, 230), (80, 225, 255))),
    "Roblox": dict(wiki="Roblox", pal=((36, 10, 18), (225, 50, 70), (255, 214, 64))),
    "Valorant": dict(wiki="Valorant", pal=((14, 20, 34), (250, 70, 85), (255, 226, 120))),
    "Counter-Strike 2": dict(wiki="Counter-Strike_2", pal=((26, 20, 12), (240, 150, 40), (120, 205, 255))),
    "EA Sports FC": dict(wiki="EA_Sports_FC", pal=((8, 22, 40), (30, 165, 112), (255, 230, 80))),
}

DEMO = dict(  # usado só se a IA falhar; fatos conhecidos do Minecraft
    game="Minecraft",
    titulo_video="5 curiosidades do Minecraft que quase ninguém conhece",
    gancho="Você sabia que o Minecraft quase teve outro nome? Prepare-se para cinco curiosidades!",
    itens=[
        dict(titulo="NOME ORIGINAL", texto="Antes de ser Minecraft, o jogo se chamava Cave Game, o jogo da caverna."),
        dict(titulo="O CRIADOR", texto="Foi criado por Markus Persson, o Notch, e a versão completa saiu em dois mil e onze."),
        dict(titulo="VENDEU DEMAIS", texto="É considerado o jogo mais vendido da história, com mais de trezentos milhões de cópias."),
        dict(titulo="COMPRA BILIONÁRIA", texto="Em dois mil e catorze, a Microsoft comprou a Mojang por dois bilhões e meio de dólares."),
        dict(titulo="O CREEPER", texto="O Creeper nasceu de um erro de programação que deixou um porco alto e comprido demais."),
    ],
    encerramento="Qual curiosidade te surpreendeu mais? Segue para ver mais!",
    descricao="Cinco curiosidades sobre o Minecraft.",
    hashtags=["minecraft", "curiosidades", "games", "gamer", "shorts"],
    demo=True,
)


def log(*a):
    print("[bot]", *a, flush=True)


# ---------------------------------------------------------------- dados
def http(url, data=None, headers=None, timeout=40):
    h = {"User-Agent": UA}
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def pick_game():
    if FORCE_GAME in GAMES:
        return FORCE_GAME, "forçado"
    end = dt.date.today() - dt.timedelta(days=1)
    start = end - dt.timedelta(days=16)
    scores = {}
    for name, g in GAMES.items():
        try:
            u = ("https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article/en.wikipedia/"
                 f"all-access/user/{g['wiki']}/daily/{start:%Y%m%d}/{end:%Y%m%d}")
            v = [i["views"] for i in http(u)["items"]]
            recent, base = float(np.mean(v[-3:])), float(np.mean(v[:-3])) or 1.0
            scores[name] = (recent / base) * math.log10(recent + 10)
            log(f"tendência {name}: {recent:.0f}/dia (x{recent/base:.2f})")
            time.sleep(0.5)
        except Exception as e:
            log("tendência falhou", name, repr(e)[:80])
    if scores:
        return max(scores, key=scores.get), "tendência Wikimedia"
    names = list(GAMES)
    return names[dt.date.today().toordinal() % len(names)], "rodízio (sem dados)"


def get_extract(game):
    try:
        t = urllib.parse.quote(GAMES[game]["wiki"])
        u = ("https://en.wikipedia.org/w/api.php?action=query&prop=extracts&explaintext=1"
             f"&exsectionformat=plain&redirects=1&format=json&titles={t}")
        pages = http(u)["query"]["pages"]
        return next(iter(pages.values())).get("extract", "")[:7000]
    except Exception as e:
        log("extrato falhou", repr(e)[:80])
        return ""


PROMPT = """Você é roteirista de vídeos curtos verticais de curiosidades sobre games, em português do Brasil.
Escreva um roteiro ORIGINAL sobre o jogo "{game}" com {n} curiosidades, usando APENAS fatos presentes no TEXTO-FONTE abaixo.
Regras: não invente números, datas ou nomes; se não tiver certeza, não use o fato; sem palavrões; sem cheats, trapaças,
apostas ou venda de itens; não diga que é oficial; tom animado e direto; frases curtas para serem narradas;
escreva números por extenso quando forem narrados. Cada texto de item: no máximo 24 palavras, com uma surpresa.
Responda SOMENTE um JSON válido neste formato:
{{"titulo_video": "até 70 caracteres, chamativo", "gancho": "até 16 palavras, uma pergunta ou afirmação forte",
"itens": [{{"titulo": "até 3 palavras", "texto": "..."}}], "encerramento": "até 14 palavras com chamada para seguir",
"descricao": "até 200 caracteres", "hashtags": ["5 a 8 hashtags sem #"]}}

TEXTO-FONTE:
{extract}"""


def llm_script(game, extract):
    tok = os.environ.get("GITHUB_TOKEN", "")
    if not tok or len(extract) < 500:
        raise RuntimeError("sem token ou sem texto-fonte")
    hdr = {"Authorization": f"Bearer {tok}", "Content-Type": "application/json",
           "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    for model in [MODEL, "openai/gpt-4o-mini"]:
        body = json.dumps({"model": model, "temperature": 0.8, "max_tokens": 1800, "messages": [
            {"role": "user", "content": PROMPT.format(game=game, n=N_ITEMS, extract=extract)}]}).encode()
        for attempt in range(2):
            try:
                r = http("https://models.github.ai/inference/chat/completions", body, hdr, 90)
                txt = r["choices"][0]["message"]["content"].strip()
                txt = re.sub(r"^```(?:json)?|```$", "", txt, flags=re.M).strip()
                s = json.loads(txt)
                items = [i for i in s["itens"] if i.get("titulo") and i.get("texto")][:N_ITEMS]
                if len(items) < 3:
                    raise ValueError("poucos itens")
                s["itens"], s["game"], s["modelo"] = items, game, model
                return s
            except urllib.error.HTTPError as e:
                log("IA", model, "erro HTTP", e.code, e.read()[:200])
                if e.code != 429:
                    break
                time.sleep(20)
            except Exception as e:
                log("IA", model, "falhou:", repr(e)[:160])
                time.sleep(5)
    raise RuntimeError("IA indisponível")


# ---------------------------------------------------------------- voz
def synth(texts):
    from kokoro_onnx import Kokoro
    k = Kokoro(f"{MODELS}/kokoro-v1.0.onnx", f"{MODELS}/voices-v1.0.bin")
    res = []
    for tx in texts:
        a, sr = k.create(tx, voice=VOICE, speed=1.08, lang="pt-br")
        a = np.asarray(a, dtype=np.float32)
        idx = np.where(np.abs(a) > 0.012)[0]
        if len(idx):
            a = a[max(0, idx[0] - 200): idx[-1] + 400]
        res.append(a)
        log(f"voz: {len(a)/sr:.1f}s  «{tx[:50]}»")
    return res, sr


# ---------------------------------------------------------------- áudio gerado por código
def midi(m):
    return 440.0 * 2 ** ((m - 69) / 12)


def make_music(dur, sr):
    n = int(dur * sr)
    t = np.arange(n) / sr
    beat = 60 / 104
    bar = beat * 4
    chords = [(57, 60, 64), (53, 57, 60), (48, 52, 55), (55, 59, 62)]
    out = np.zeros(n, np.float32)
    for i in range(int(dur / bar) + 2):
        s, e = int(i * bar * sr), min(n, int((i + 1) * bar * sr))
        if s >= n:
            break
        tt = t[s:e] - i * bar
        ch = chords[i % 4]
        env = np.minimum(1, tt / 0.25) * np.minimum(1, (bar - tt) / 0.15)
        pad = sum(np.sin(2 * np.pi * midi(m) * tt) + 0.4 * np.sin(2 * np.pi * midi(m) * 2.004 * tt) for m in ch) / 6
        gate = (np.sin(2 * np.pi * tt / (beat / 2)) > -0.2).astype(np.float32)
        bass = np.sin(2 * np.pi * midi(ch[0] - 24) * tt) * (0.5 + 0.5 * gate)
        out[s:e] += (pad * env * 0.55 + bass * env * 0.5).astype(np.float32)
    rng = np.random.default_rng(7)
    for b in range(int(dur / beat) + 1):
        s = int(b * beat * sr)
        k = np.arange(int(0.22 * sr)) / sr
        kick = np.sin(2 * np.pi * (45 * k + 75 * (1 - np.exp(-k * 30)) / 30 * 0 + 90 * np.exp(-k * 25) / 25)) * np.exp(-k * 16)
        e = min(n, s + len(kick))
        out[s:e] += 0.9 * kick[: e - s]
        hs = int((b + 0.5) * beat * sr)
        hh = rng.standard_normal(int(0.05 * sr)).astype(np.float32)
        hh = np.diff(hh, prepend=0) * np.exp(-np.arange(len(hh)) / sr * 70)
        e = min(n, hs + len(hh))
        if hs < n:
            out[hs:e] += 0.25 * hh[: e - hs]
    return out / (np.abs(out).max() + 1e-6)


def whoosh(sr, d=0.45):
    n = int(d * sr)
    x = np.random.default_rng(3).standard_normal(n).astype(np.float32)
    k = np.linspace(40, 4, n)
    y = np.cumsum(x) / np.maximum(1, k * 3)
    y = y - np.convolve(y, np.ones(400) / 400, mode="same")
    env = np.sin(np.linspace(0, np.pi, n)) ** 2
    y = y * env
    return y / (np.abs(y).max() + 1e-6)


# ---------------------------------------------------------------- visual
@lru_cache(None)
def font(name, size):
    return ImageFont.truetype(f"{ASSETS}/{name}", size)


ANTON, POP = "Anton-Regular.ttf", "Poppins-Bold.ttf"


def ease_out_back(x):
    x = min(1.0, max(0.0, x))
    c1, c3 = 1.70158, 2.70158
    return 1 + c3 * (x - 1) ** 3 + c1 * (x - 1) ** 2


def ease_out(x):
    x = min(1.0, max(0.0, x))
    return 1 - (1 - x) ** 3


BW, BH = W // 4, H // 4
GX, GY = np.meshgrid(np.linspace(0, 1, BW, dtype=np.float32), np.linspace(0, 1, BH, dtype=np.float32))
_r = np.random.default_rng(11)
PART = _r.random((46, 5)).astype(np.float32)  # x, y0, vel, tamanho, fase


def background(t, pal, cy):
    c1, c2, acc = [np.array(c, np.float32) for c in pal]
    v = 0.5 + 0.5 * np.sin(GX * 3.2 + t * 0.7) * np.cos(GY * 2.4 - t * 0.5)
    v2 = 0.5 + 0.5 * np.sin((GX + GY) * 4.0 - t * 0.9)
    mix = (0.45 * GY + 0.3 * v + 0.25 * v2)[..., None]
    img = c1 * (1 - mix) + c2 * mix * 0.6
    ang = np.arctan2(GY - cy, (GX - 0.5) * (W / H))
    dist = np.sqrt(((GX - 0.5) * (W / H)) ** 2 + (GY - cy) ** 2)
    rays = (np.sin(ang * 14 + t * 0.9) > 0.55).astype(np.float32) * np.clip(1.1 - dist * 1.6, 0, 1)
    img += rays[..., None] * acc * 0.16
    vig = 1 - 1.1 * ((GX - 0.5) ** 2 + (GY - 0.5) ** 2)
    img *= np.clip(vig, 0.25, 1)[..., None]
    im = Image.fromarray(np.clip(img, 0, 255).astype(np.uint8))
    d = ImageDraw.Draw(im)
    for x, y0, vel, sz, ph in PART:
        y = (y0 - (0.03 + 0.07 * vel) * t) % 1.0
        px, py, r = x * BW + 6 * math.sin(t * 1.3 + ph * 9), y * BH, 1.5 + sz * 4
        col = tuple(int(c1[i] * 0.4 + acc[i] * 0.45 + 40) for i in range(3))
        d.rectangle([px, py, px + r, py + r], fill=col)
    return im.resize((W, H), Image.BICUBIC)


def text_layer(txt, fnt, fill, stroke=0, stroke_fill=(0, 0, 0)):
    box = ImageDraw.Draw(Image.new("L", (1, 1))).textbbox((0, 0), txt, font=fnt, stroke_width=stroke)
    w, h = box[2] - box[0] + 24, box[3] - box[1] + 24
    im = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    ImageDraw.Draw(im).text((12 - box[0], 12 - box[1]), txt, font=fnt, fill=fill,
                            stroke_width=stroke, stroke_fill=stroke_fill)
    return im


def put(fg, layer, cx, cy, scale=1.0, alpha=1.0, rot=0.0):
    if scale <= 0.02 or alpha <= 0.01:
        return
    if scale != 1.0:
        layer = layer.resize((max(1, int(layer.width * scale)), max(1, int(layer.height * scale))), Image.BILINEAR)
    if rot:
        layer = layer.rotate(rot, resample=Image.BILINEAR, expand=True)
    if alpha < 1.0:
        a = layer.getchannel("A").point(lambda p: int(p * alpha))
        layer = layer.copy()
        layer.putalpha(a)
    fg.alpha_composite(layer, (int(cx - layer.width / 2), int(cy - layer.height / 2)))


def wrap(txt, fnt, maxw):
    lines, cur = [], ""
    for w in txt.split():
        trial = (cur + " " + w).strip()
        if fnt.getlength(trial) <= maxw or not cur:
            cur = trial
        else:
            lines.append(cur)
            cur = w
    return lines + [cur]


def caption_groups(words):
    groups, cur = [], []
    for w in words:
        cur.append(w)
        if len(cur) >= 3 or re.search(r"[.!?,;:]$", w["w"]):
            groups.append(cur)
            cur = []
    if cur:
        groups.append(cur)
    return groups


def draw_captions(fg, scene, t, acc):
    gs = scene["groups"]
    active = None
    for g in gs:
        if g[0]["s"] <= t:
            active = g
    if not active:
        return
    fnt = font(ANTON, 100)
    ws = [fnt.getlength(w["w"].upper()) for w in active]
    gap = 36
    total = sum(ws) + gap * (len(ws) - 1)
    x = (W - total) / 2
    cy = 1430
    for w, wd in zip(active, ws):
        on = w["s"] <= t < w["e"]
        pop = ease_out_back((t - w["s"]) / 0.14) if t >= w["s"] else 0
        lay = text_layer(w["w"].upper(), fnt, acc if on else (255, 255, 255), 12)
        put(fg, lay, x + wd / 2, cy, 1.0 + (0.10 * pop if on else 0))
        x += wd + gap


def render(t, scene, idx, nscene, pal, game_name):
    c1, c2, acc = pal
    lt = t - scene["start"]
    kind = scene["kind"]
    cy = 0.30 if kind == "item" else 0.36
    bg = background(t, pal, cy).convert("RGBA")
    fg = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(fg)
    # barras de progresso estilo stories
    bw = (W - 120 - 10 * (nscene - 1)) / nscene
    for i in range(nscene):
        x0 = 60 + i * (bw + 10)
        d.rounded_rectangle([x0, 64, x0 + bw, 76], 6, fill=(255, 255, 255, 70))
        p = 1.0 if i < idx else (min(1, lt / scene["dur"]) if i == idx else 0)
        if p > 0:
            d.rounded_rectangle([x0, 64, x0 + bw * p, 76], 6, fill=acc + (255,))
    put(fg, text_layer(game_name.upper(), font(POP, 40), (255, 255, 255), 0), 190, 130, 1.0, 0.9)
    d.rounded_rectangle([60, 104, 76, 156], 5, fill=acc + (255,))

    if kind == "hook":
        s = ease_out_back(lt / 0.5) * (1 + 0.05 * math.sin(lt * 9))
        shake = 6 * math.sin(lt * 40) * max(0, 1 - lt * 2)
        put(fg, text_layer("VOCÊ SABIA?", font(ANTON, 170), (255, 255, 255), 14), W / 2 + shake, 640, s, rot=4 * math.sin(lt * 3))
        put(fg, text_layer(game_name.upper(), font(ANTON, 130), acc, 12), W / 2, 860, ease_out_back((lt - 0.25) / 0.5))
        r = 40 + 18 * math.sin(lt * 6)
        d.ellipse([W / 2 - r, 1090 - r, W / 2 + r, 1090 + r], outline=acc + (255,), width=10)
    elif kind == "item":
        pop = ease_out_back(lt / 0.55)
        for k in range(3):
            rr = 250 + ((lt * 140 + k * 70) % 210)
            a = int(150 * (1 - (rr - 250) / 210))
            d.ellipse([W / 2 - rr, 600 - rr, W / 2 + rr, 600 + rr], outline=acc + (max(0, a),), width=8)
        r = 235 * pop
        d.ellipse([W / 2 - r, 600 - r, W / 2 + r, 600 + r], fill=acc + (255,))
        put(fg, text_layer(str(scene["num"]), font(ANTON, 400), c1, 0), W / 2, 590, pop * (1 + 0.04 * math.sin(lt * 7)))
        sl = ease_out(lt / 0.45)
        lines = wrap(scene["title"].upper(), font(ANTON, 128), W - 140)
        for j, ln in enumerate(lines[:3]):
            put(fg, text_layer(ln, font(ANTON, 128), (255, 255, 255), 12), W / 2 + (1 - sl) * 500, 1010 + j * 150, 1, sl)
    else:  # outro
        put(fg, text_layer("SEGUE PARA MAIS", font(ANTON, 128), (255, 255, 255), 12), W / 2, 700, ease_out_back(lt / 0.5))
        put(fg, text_layer("CURIOSIDADES GAMER", font(ANTON, 96), acc, 10), W / 2, 880, ease_out_back((lt - 0.2) / 0.5))
        by = 1080 + 26 * abs(math.sin(lt * 5))
        d.polygon([(W / 2 - 70, by), (W / 2 + 70, by), (W / 2, by + 95)], fill=acc + (255,))

    draw_captions(fg, scene, t, acc)
    # transição: faixa diagonal + flash
    if lt < 0.38:
        p = lt / 0.38
        x = -500 + p * (W + 1000)
        d.polygon([(x, 0), (x + 420, 0), (x + 220, H), (x - 200, H)], fill=acc + (230,))
        fg = Image.alpha_composite(fg, Image.new("RGBA", (W, H), (255, 255, 255, int(70 * (1 - p)))))
    return Image.alpha_composite(bg, fg).convert("RGB")


# ---------------------------------------------------------------- montagem
def build_scenes(s, wavs, sr):
    texts = [s["gancho"]] + [i["texto"] for i in s["itens"]] + [s["encerramento"]]
    kinds = ["hook"] + ["item"] * len(s["itens"]) + ["outro"]
    scenes, t0 = [], 0.0
    for n, (tx, a, kd) in enumerate(zip(texts, wavs, kinds)):
        lead, tail = 0.35, 0.25
        sp = len(a) / sr
        dur = lead + sp + tail
        words = tx.split()
        wt = np.array([len(re.sub(r"\W", "", w)) + 1.5 + (3 if re.search(r"[.!?,;:]$", w) else 0) for w in words], float)
        cuts = np.concatenate([[0], np.cumsum(wt)]) / wt.sum() * sp
        ws = [dict(w=w, s=lead + cuts[i], e=lead + cuts[i + 1]) for i, w in enumerate(words)]
        sc = dict(kind=kd, start=t0, dur=dur, groups=caption_groups(ws), lead=lead, audio=a)
        if kd == "item":
            sc["num"], sc["title"] = n, s["itens"][n - 1]["titulo"]
        # tempos de palavras são relativos à cena; converte para absolutos
        for g in sc["groups"]:
            for w in g:
                w["s"] += t0
                w["e"] += t0
        scenes.append(sc)
        t0 += dur
    return scenes, t0


def main():
    os.makedirs(WORK, exist_ok=True)
    game, why = pick_game()
    log("jogo escolhido:", game, "-", why)
    extract = get_extract(game)
    try:
        s = llm_script(game, extract)
        log("roteiro gerado pela IA:", s["titulo_video"])
    except Exception as e:
        log("USANDO ROTEIRO DE DEMONSTRAÇÃO:", repr(e)[:100])
        s = dict(DEMO)
        s["itens"] = s["itens"][:N_ITEMS]
        game = "Minecraft"
    gm = GAMES[game]
    texts = [s["gancho"]] + [i["texto"] for i in s["itens"]] + [s["encerramento"]]
    wavs, sr = synth(texts)
    scenes, total = build_scenes(s, wavs, sr)

    # trilha de voz + música + efeitos
    n = int((total + 0.4) * sr)
    voice = np.zeros(n, np.float32)
    sfx = np.zeros(n, np.float32)
    wh = whoosh(sr)
    for sc in scenes:
        st = int(sc["start"] * sr)
        a = sc["audio"]
        o = st + int(sc["lead"] * sr)
        voice[o:o + len(a)] += a[: n - o]
        sfx[st:st + len(wh)] += 0.8 * wh[: n - st]
    music = make_music(total + 0.4, sr)[:n]
    env = np.convolve(np.abs(voice), np.ones(int(0.12 * sr)) / (0.12 * sr), mode="same")
    duck = 1 - 0.75 * np.clip(env * 12, 0, 1)
    mix = voice * 1.0 + music * 0.20 * duck + sfx * 0.18
    mix = mix / max(1.0, float(np.abs(mix).max()) / 0.95)
    sf.write(f"{WORK}/audio.wav", mix, sr)

    # vídeo: quadros -> ffmpeg
    out_mp4 = f"{OUT}/video.mp4"
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}",
           "-r", str(FPS), "-i", "-", "-i", f"{WORK}/audio.wav", "-c:v", "libx264", "-preset", "veryfast",
           "-crf", "21", "-pix_fmt", "yuv420p", "-af", "loudnorm=I=-14:TP=-1.5:LRA=11", "-ar", "48000",
           "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", "-shortest", out_mp4]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    nframes = int(total * FPS) + 6
    t_start, si = time.time(), 0
    for f in range(nframes):
        t = f / FPS
        while si < len(scenes) - 1 and t >= scenes[si + 1]["start"]:
            si += 1
        img = render(t, scenes[si], si, len(scenes), gm["pal"], game)
        if f == int((scenes[1]["start"] + 1.2) * FPS):
            img.convert("RGB").save(f"{OUT}/miniatura.jpg", quality=90)
        proc.stdin.write(img.tobytes())
        if f % 150 == 0:
            log(f"quadro {f}/{nframes}  ({time.time()-t_start:.0f}s)")
    proc.stdin.close()
    proc.wait()

    tags = " ".join("#" + h.strip("# ") for h in s.get("hashtags", [])[:8])
    desc = (f"{s.get('descricao','')}\n\n{tags}\n\nConteúdo independente, sem vínculo com os titulares do jogo; "
            f"nomes e marcas pertencem aos seus donos. Narração com voz sintética.\n"
            f"Fatos baseados na Wikipédia (CC BY-SA 4.0): https://en.wikipedia.org/wiki/{gm['wiki']}")
    meta = dict(game=game, motivo=why, titulo=s["titulo_video"], descricao=desc, roteiro=s,
                duracao_s=round(total, 1), modelo_ia=None if s.get("demo") else s.get("modelo"),
                voz="Kokoro-82M (Apache-2.0) " + VOICE, demo=bool(s.get("demo")))
    json.dump(meta, open(f"{OUT}/metadata.json", "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    log(f"PRONTO: {out_mp4}  {total:.1f}s  render {time.time()-t_start:.0f}s")


if __name__ == "__main__":
    main()
