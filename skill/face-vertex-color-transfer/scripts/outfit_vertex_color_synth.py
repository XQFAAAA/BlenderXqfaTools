"""按参考服装集合（8d8097bc 的 Component 3 Up01 / 4 Down01 / 5 Fx01 / 6 Item）
的顶点色规律，为 C3 集合内全部物体（含隐藏物体、子集合）合成 COLOR 顶点色。

通道语义（raw 0~255）：
  R 视线深度偏移：服装/道具/身体基本恒 0；仅上衣前胸极小饰件（n<=10 的小岛）R 0.5~1
  G 描边挤出距离：按“连通岛（部件）”为单位取值，岛内近乎恒定，岛间随位置/尺寸平滑变化
  B 类型掩码：恒 0（脸部才有 0/1 掩码）
  A 描边透明度：多数岛=1；透明/花边岛较低（上衣约 29% 顶点 A<0.9、下装约 6%），Fx 小碎片岛 A=0

用法（Blender 内）：
  import importlib.util
  spec = importlib.util.spec_from_file_location("ovcs", r".../outfit_vertex_color_synth.py")
  m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
  m.run_outfit(collection="C3")
"""
import numpy as np

DEFAULT_CONFIG = {
    "collection": "C3",
    "attr": "COLOR",
    "seed": 2026,
    "verbose": True,
}

# 来源各部件“顶点加权 G”的 21 点分位表（Component 3 Up01 / 4 Down01 / 5 Fx01 / 6 Item）
G_QUANT = {
    "upper": [0.0, 0.0627, 0.1451, 0.149, 0.1569, 0.1725, 0.1765, 0.1765, 0.1765, 0.1882,
              0.1961, 0.2118, 0.2314, 0.2392, 0.2588, 0.2784, 0.2863, 0.3176, 0.3608,
              0.4549, 0.7059],
    "down": [0.0, 0.1765, 0.2235, 0.2431, 0.2627, 0.2706, 0.302, 0.3725, 0.4078, 0.4275,
             0.4353, 0.4353, 0.4353, 0.4392, 0.498, 0.502, 0.502, 0.549, 0.6078, 0.6667,
             0.7255],
    "fx": [0.0, 0.0275, 0.0314, 0.0314, 0.0549, 0.0667, 0.0667, 0.0667, 0.0706, 0.0706,
           0.0706, 0.0706, 0.0706, 0.0706, 0.0706, 0.0706, 0.0706, 0.0706, 0.0706,
           0.0706, 0.149],
    "item": [0.0, 0.0235, 0.0392, 0.0588, 0.0706, 0.0902, 0.0902, 0.102, 0.1059, 0.1176,
             0.1176, 0.1176, 0.1176, 0.1216, 0.1216, 0.1255, 0.1294, 0.1529, 0.1765,
             0.1765, 0.1804],
}

# 来源岛级 G 线性模型系数 [1, cx/H, cy/H, cz/H, ln(n), dx/H, dy/H, dz/H, L/H, W/H]
G_COEF = {
    "upper": [0.315, -0.024, 0.092, -0.140, -0.017, 0.362, 0.861, 1.054, -1.248, 0.226],
    "down": [0.530, 0.062, -0.922, -0.259, 0.033, 0.441, 0.223, -0.157, -0.213, -0.609],
    "item": [0.069, -0.033, 0.107, 0.126, -0.015, 0.019, 0.104, -0.128, 0.122, 0.223],
    "fx": [0.089, 0.062, 0.099, -0.074, -0.008, -0.263, -0.458, -0.557, 0.791, 0.297],
}

# 目标物体 → 来源部件类别（按名称语义映射）
CATEGORY_RULES = [
    ("upper", ("upper",)),
    ("down", ("down",)),
    ("body", ("body",)),
    ("fx", ("alpha05",)),
    ("down", ("alpha04", "alpha02", "alpha09")),
    ("upper", ("alpha06", "alpha07")),
    ("item", ("alpha01", "alpha03", "alpha08")),
]


def _category(name):
    n = name.lower()
    for cat, keys in CATEGORY_RULES:
        for k in keys:
            if k in n:
                return cat
    return "item"


def _smoothstep(x):
    x = np.clip(x, 0.0, 1.0)
    return x * x * (3 - 2 * x)


def _hash1(cen, seed):
    v = np.sin(cen[0] * 12.9898 + cen[1] * 78.233 + cen[2] * 37.719 + seed * 0.017) * 43758.5453
    return float(v - np.floor(v))


def _islands(nv, lv, ls, lt):
    parent = np.arange(nv, dtype=np.int64)

    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    for s, t in zip(ls, lt):
        idx = lv[s:s + t]
        a = int(idx[0])
        for i in range(1, t):
            b = int(idx[i])
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[rb] = ra
    roots = {}
    lab = np.zeros(nv, dtype=np.int64)
    nis = 0
    for v in range(nv):
        r = find(v)
        if r not in roots:
            roots[r] = nis
            nis += 1
        lab[v] = roots[r]
    return lab, nis


def _island_features(co, lab, nis):
    H = max(co[:, 2].max() - co[:, 2].min(), 1e-6)
    feats = []
    for c in range(nis):
        m = np.where(lab == c)[0]
        n = len(m)
        p = co[m]
        cen = p.mean(0)
        if n >= 3:
            q = p - cen
            u, s, vt = np.linalg.svd(q, full_matrices=False)
            proj = q @ vt.T
            L = float(proj[:, 0].max() - proj[:, 0].min())
            W = float(np.percentile(proj[:, 1], 95) - np.percentile(proj[:, 1], 5)) if n >= 6 else 0.0
            axis = vt[0]
        else:
            L = 0.0; W = 0.0
            axis = np.array([0.0, 0.0, 1.0])
        feats.append(dict(m=m, n=n, cen=cen, L=L / H, W=W / H, axis=axis,
                          dx=float(p[:, 0].max() - p[:, 0].min()) / H,
                          dy=float(p[:, 1].max() - p[:, 1].min()) / H,
                          dz=float(p[:, 2].max() - p[:, 2].min()) / H))
    return feats, H


def _quantile_map(scores, sizes, qtable):
    """按分数升序把目标岛映射到来源岛级 G 的分位表；按顶点数加权定位，
    使顶点加权的 G 分布与来源一致（而非仅岛数分布一致）。"""
    n = len(scores)
    order = np.argsort(scores)
    q = np.array(qtable)
    xs = np.linspace(0, 1, len(q))
    out = np.zeros(n)
    if n == 1:
        out[0] = q[len(q) // 2]
        return out
    sz = np.array(sizes, dtype=float)[order]
    tot = max(sz.sum(), 1.0)
    cum = np.cumsum(sz)
    pos = (cum - 0.5 * sz) / tot
    vals = np.interp(pos, xs, q)
    out[order] = vals
    return out


def _synth_object(obj, attr="COLOR", seed=2026):
    import bpy
    me = obj.data
    nv = len(me.vertices)
    co = np.zeros(nv * 3); me.vertices.foreach_get("co", co); co = co.reshape(-1, 3)
    nl = len(me.loops)
    lv = np.zeros(nl, dtype=np.int32); me.loops.foreach_get("vertex_index", lv)
    ls = np.zeros(len(me.polygons), dtype=np.int32); me.polygons.foreach_get("loop_start", ls)
    lt = np.zeros(len(me.polygons), dtype=np.int32); me.polygons.foreach_get("loop_total", lt)

    cat = _category(obj.name)
    bmin, bmax = co.min(0), co.max(0)
    H = max(bmax[2] - bmin[2], 1e-6)
    lab, nis = _islands(nv, lv, ls, lt)
    feats, H = _island_features(co, lab, nis)
    # 用几何签名（顶点数 + 包围盒）生成稳定种子：几何相同的隐藏/显示副本得到完全相同的顶点色
    sig = "%d|%.3f,%.3f,%.3f|%.3f,%.3f,%.3f" % (
        nv, bmin[0], bmin[1], bmin[2], bmax[0], bmax[1], bmax[2])
    mseed = seed + (sum((i + 1) * ord(ch) for i, ch in enumerate(sig)) % 9973)

    G_v = np.zeros(nv); A_v = np.ones(nv); R_v = np.zeros(nv)

    # ---------------- G ----------------
    if cat == "body":
        for f in feats:
            h = _hash1(f["cen"], mseed + 11)
            g = 0.19 + 0.03 * (h - 0.5) + 0.015 * ((f["cen"][2] - 1.1) / 0.1)
            G_v[f["m"]] = np.clip(g, 0.15, 0.26)
    else:
        coef = np.array(G_COEF[cat])
        scores = np.zeros(nis)
        for i, f in enumerate(feats):
            x = np.array([1.0, (f["cen"][0] - bmin[0]) / H, (f["cen"][1] - bmin[1]) / H,
                          (f["cen"][2] - bmin[2]) / H, np.log(max(f["n"], 1)),
                          f["dx"], f["dy"], f["dz"], f["L"], f["W"]])
            noise = 0.06 if cat != "fx" else 0.004
            scores[i] = float(x @ coef) + noise * (_hash1(f["cen"], mseed + 23) - 0.5)
        gvals = _quantile_map(scores, [f["n"] for f in feats], G_QUANT[cat])
        for i, f in enumerate(feats):
            G_v[f["m"]] = gvals[i]

    # ---------------- A ----------------
    total = float(nv)
    if cat == "upper":
        cand = []
        for i, f in enumerate(feats):
            zn = (f["cen"][2] - bmin[2]) / H
            if zn < 0.40:
                continue
            score = _hash1(f["cen"], mseed + 31) + 0.55 * zn - 0.10 * np.log(max(f["n"], 1)) / np.log(200)
            cand.append((score, i))
        cand.sort(reverse=True)
        cum = 0.0; chosen = set()
        for score, i in cand:
            if cum >= 0.37 * total:
                break
            chosen.add(i); cum += feats[i]["n"]
        for i in chosen:
            f = feats[i]
            h1 = _hash1(f["cen"], mseed + 37)
            h2 = _hash1(f["cen"], mseed + 41)
            mean = 0.38 + 0.50 * h1
            amp = 0.25 + 0.25 * h2
            p = co[f["m"]]
            proj = (p - f["cen"]) @ f["axis"]
            rng = proj.max() - proj.min()
            u = (proj - proj.min()) / rng if rng > 1e-9 else np.full(f["n"], 0.5)
            A_v[f["m"]] = np.clip(mean + amp * (2 * u - 1), 0.10, 1.0)
    elif cat == "down":
        cand = []
        for i, f in enumerate(feats):
            zn = (f["cen"][2] - bmin[2]) / H
            if zn < 0.75:
                continue
            score = _hash1(f["cen"], mseed + 31) - 0.08 * np.log(max(f["n"], 1)) / np.log(200)
            cand.append((score, i))
        cand.sort(reverse=True)
        cum = 0.0; chosen = set()
        for score, i in cand:
            if cum >= 0.08 * total:
                break
            chosen.add(i); cum += feats[i]["n"]
        for i in chosen:
            f = feats[i]
            h1 = _hash1(f["cen"], mseed + 37)
            h2 = _hash1(f["cen"], mseed + 41)
            mean = 0.68 + 0.19 * h1
            amp = 0.15 + 0.20 * h2
            p = co[f["m"]]
            proj = (p - f["cen"]) @ f["axis"]
            rng = proj.max() - proj.min()
            u = (proj - proj.min()) / rng if rng > 1e-9 else np.full(f["n"], 0.5)
            A_v[f["m"]] = np.clip(mean + amp * (2 * u - 1), 0.10, 1.0)
    elif cat == "fx":
        for f in feats:
            A_v[f["m"]] = 0.0 if f["n"] < 40 else 1.0
    # item / body: A=1

    # ---------------- R ----------------
    if cat == "upper":
        cand = []
        for i, f in enumerate(feats):
            if f["n"] <= 10 and f["cen"][1] < 0.0 and 0.95 <= f["cen"][2] <= 1.25:
                cand.append((_hash1(f["cen"], mseed + 53), i))
        cand.sort(reverse=True)
        cum = 0.0; chosen = set()
        for score, i in cand:
            if cum >= 0.009 * total:
                break
            chosen.add(i); cum += feats[i]["n"]
        for i in chosen:
            m = feats[i]["m"]
            p = co[m]
            h = np.sin(p[:, 0] * 91.7 + p[:, 1] * 37.3 + p[:, 2] * 53.9 + mseed * 0.07) * 43758.5453
            h = h - np.floor(h)
            R_v[m] = np.clip(0.55 + 0.42 * h, 0.0, 1.0)

    vcol = np.stack([R_v, G_v, np.zeros(nv), A_v], 1)
    vcol = np.round(np.clip(vcol, 0, 1) * 255.0) / 255.0

    ca = me.color_attributes[attr]
    if ca.domain == "CORNER":
        cols = vcol[lv]
        for i, d in enumerate(ca.data):
            d.color_srgb = (float(cols[i, 0]), float(cols[i, 1]), float(cols[i, 2]), float(cols[i, 3]))
    else:
        for i, d in enumerate(ca.data):
            d.color_srgb = (float(vcol[i, 0]), float(vcol[i, 1]), float(vcol[i, 2]), float(vcol[i, 3]))
    me.update()
    return dict(name=obj.name, cat=cat, nv=nv, nis=nis,
                mean=vcol.mean(0).round(3).tolist(),
                Rhi=float((vcol[:, 0] > 0.3).mean()),
                Alow=float((vcol[:, 3] < 0.9).mean()),
                Gstd=float(vcol[:, 1].std()))


def run_outfit(cfg=None):
    import bpy
    c = dict(DEFAULT_CONFIG)
    if cfg:
        c.update(cfg)
    col = bpy.data.collections[c["collection"]]
    objs = [o for o in col.all_objects if o.type == "MESH" and o.data.color_attributes.get(c["attr"])]
    report = []
    for o in objs:
        r = _synth_object(o, c["attr"], c["seed"])
        report.append(r)
        if c["verbose"]:
            print("[outfit_vcol] %-28s %-5s v=%5d isl=%4d mean=%s R>0.3=%.3f A<0.9=%.2f Gstd=%.3f" % (
                r["name"], r["cat"], r["nv"], r["nis"], r["mean"], r["Rhi"], r["Alow"], r["Gstd"]))
    if c["verbose"]:
        print("[outfit_vcol] applied to %d objects in collection '%s' (incl. hidden & sub-collections)" % (
            len(report), c["collection"]))
    return report
