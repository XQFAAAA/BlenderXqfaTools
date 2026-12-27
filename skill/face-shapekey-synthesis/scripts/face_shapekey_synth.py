"""Face shape-key synthesis helpers for Blender.

- Copy / merge / blend existing shape keys by semantic recipes.
- Validate eye closure using eyelid rim gap (not max displacement).
- Validate brow-face penetration with BVH signed distance and push clipped
  brow vertices out along the face-skin normal.

Run inside Blender (bpy + numpy + mathutils). Example via Blender MCP:
    exec(open(r'f:/.../skill/face-shapekey-synthesis/scripts/face_shapekey_synth.py', encoding='utf-8').read())
    obj = bpy.data.objects['R3LaiyaMd010031Face']
    created = apply_recipes(obj, {
        'E_Close': [('eye01', 1.0)],
        'B_Anger': [('eyebrow01', 1.0), ('eyebrow02', 1.0)],
    })
    loops = find_eye_loops(obj)
    print(eye_closure_metrics(obj, ['E_Close', 'E_Smile_L', 'E_Smile_R'], loops))
    print(brow_penetration(obj, created))
    print(fix_brow_penetration(obj, created))
"""

import bpy
import numpy as np
from collections import defaultdict, Counter
from mathutils.bvhtree import BVHTree


# ---------------------------------------------------------------------------
# data access
# ---------------------------------------------------------------------------

def get_basis_and_displacements(obj):
    """Return (basis Nx3, {key_name: Nx3 displacement relative to Basis})."""
    me = obj.data
    n = len(me.vertices)
    kbs = me.shape_keys.key_blocks
    basis = np.zeros(n * 3, dtype=np.float32)
    kbs[0].data.foreach_get('co', basis)
    basis = basis.reshape(n, 3).astype(np.float64)
    disp = {}
    for kb in kbs[1:]:
        co = np.zeros(n * 3, dtype=np.float32)
        kb.data.foreach_get('co', co)
        disp[kb.name] = co.reshape(n, 3).astype(np.float64) - basis
    return basis, disp


def set_active_basis(obj):
    """Reset the active shape key to Basis (index 0)."""
    obj.active_shape_key_index = 0


# ---------------------------------------------------------------------------
# recipe synthesis (copy / merge / blend)
# ---------------------------------------------------------------------------

def apply_recipes(obj, recipes, overwrite=True):
    """Create or overwrite shape keys from existing keys.

    recipes: {new_key_name: [(existing_key_name, weight), ...]}
    new coords = Basis + sum(weight * displacement(existing_key))
    Existing keys are never modified. New keys are relative to Basis with
    value=0 and slider range [0, 1].
    """
    me = obj.data
    n = len(me.vertices)
    kbs = me.shape_keys.key_blocks
    basis = np.zeros(n * 3, dtype=np.float32)
    kbs[0].data.foreach_get('co', basis)
    basis = basis.reshape(n, 3).astype(np.float64)

    disp = {}
    for kb in kbs[:]:
        co = np.zeros(n * 3, dtype=np.float32)
        kb.data.foreach_get('co', co)
        disp[kb.name] = co.reshape(n, 3).astype(np.float64) - basis

    kbmap = {kb.name: kb for kb in kbs}
    written = []
    for name, terms in recipes.items():
        field = np.zeros((n, 3), dtype=np.float64)
        for key_name, weight in terms:
            if key_name not in disp:
                raise KeyError('missing existing shape key: %s' % key_name)
            field += float(weight) * disp[key_name]
        pos = basis + field
        kb = kbmap.get(name)
        if kb is None:
            kb = obj.shape_key_add(name=name, from_mix=False)
            kbmap[name] = kb
        elif not overwrite:
            continue
        kb.data.foreach_set('co', pos.astype(np.float32).ravel())
        kb.value = 0.0
        kb.slider_min = 0.0
        kb.slider_max = 1.0
        kb.mute = False
        written.append(name)
    me.update()
    return written


# ---------------------------------------------------------------------------
# topology helpers
# ---------------------------------------------------------------------------

def _components(me):
    """Connected components of mesh vertices, sorted by descending size."""
    n = len(me.vertices)
    parent = list(range(n))

    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for e in me.edges:
        union(e.vertices[0], e.vertices[1])
    groups = defaultdict(list)
    for i in range(n):
        groups[find(i)].append(i)
    return sorted(groups.values(), key=lambda x: -len(x))


def _main_skin_faces(me, main_comp):
    main_set = set(int(v) for v in main_comp)
    return [tuple(p.vertices) for p in me.polygons
            if all(v in main_set for v in p.vertices)]


def _main_boundary_loops(me, main_comp):
    """Boundary edge loops (edges used by exactly one polygon) of the main skin."""
    edge_cnt = Counter()
    for p in me.polygons:
        vs = list(p.vertices)
        for a, b in zip(vs, vs[1:] + vs[:1]):
            edge_cnt[(min(a, b), max(a, b))] += 1
    main_set = set(int(v) for v in main_comp)
    adj = defaultdict(list)
    for (a, b), c in edge_cnt.items():
        if c == 1 and a in main_set and b in main_set:
            adj[a].append(b)
            adj[b].append(a)
    loops = []
    visited = set()
    for start in adj:
        if start in visited:
            continue
        stack = [start]
        comp = []
        while stack:
            u = stack.pop()
            if u in visited:
                continue
            visited.add(u)
            comp.append(u)
            for v in adj[u]:
                if v not in visited:
                    stack.append(v)
        loops.append(comp)
    return loops


# ---------------------------------------------------------------------------
# eye closure validation (eyelid rim gap, NOT max displacement)
# ---------------------------------------------------------------------------

def find_eye_loops(obj, z_min=1.36, z_max=1.41, x_abs_min=0.008, x_abs_max=0.06):
    """Extract left/right eye opening boundary loops from the main face skin.

    Returns [{'side': 'L'/'R', 'verts': np.array(int)}].
    """
    me = obj.data
    basis, _ = get_basis_and_displacements(obj)
    comps = _components(me)
    loops = _main_boundary_loops(me, comps[0])
    result = []
    for comp in loops:
        p = basis[comp]
        if (p[:, 2].min() > z_min and p[:, 2].max() < z_max
                and np.abs(p[:, 0]).min() > x_abs_min
                and np.abs(p[:, 0]).max() < x_abs_max):
            result.append({
                'side': 'L' if p[:, 0].mean() > 0 else 'R',
                'verts': np.array(sorted(comp), dtype=int),
            })
    return result


def eye_closure_metrics(obj, key_names=None, loops=None, center_band=0.006):
    """Measure eyelid closure for keys from eye-rim upper/lower gap.

    gap: vertical gap at the eye center column (>0 open, <=0 closed/overlap)
    mindist: minimum 3D distance between upper and lower rim vertices
    closure: 1 - gap / gap_basis
    """
    basis, disp = get_basis_and_displacements(obj)
    if loops is None:
        loops = find_eye_loops(obj)

    def metrics(pos):
        res = {}
        for lp in loops:
            verts = lp['verts']
            rest = basis[verts]
            p = pos[verts]
            cz = 0.5 * (rest[:, 2].min() + rest[:, 2].max())
            cx = 0.5 * (rest[:, 0].min() + rest[:, 0].max())
            up = rest[:, 2] >= cz
            dn = ~up
            near = np.abs(p[:, 0] - cx) < center_band
            if (up & near).any() and (dn & near).any():
                gap = float(p[up & near, 2].min() - p[dn & near, 2].max())
            else:
                gap = float('nan')
            u, d = p[up], p[dn]
            if len(u) and len(d):
                mind = float(np.linalg.norm(u[:, None, :] - d[None, :, :], axis=2).min())
            else:
                mind = float('nan')
            res[lp['side']] = {'gap': gap, 'mindist': mind}
        return res

    base = metrics(basis)
    out = {'BASIS': base}
    names = list(disp.keys()) if key_names is None else key_names
    for name in names:
        if name not in disp:
            continue
        m = metrics(basis + disp[name])
        for side, val in m.items():
            g0 = base[side]['gap']
            g1 = val['gap']
            val['closure'] = float(1.0 - g1 / g0) if abs(g0) > 1e-12 else float('nan')
        out[name] = m
    return out


# ---------------------------------------------------------------------------
# brow penetration validation & push-out fix
# ---------------------------------------------------------------------------

def find_brow_verts(obj, z_min=1.40, y_max=-0.015):
    """Brow geometry vertices: non-main components in the brow region."""
    me = obj.data
    basis, _ = get_basis_and_displacements(obj)
    comps = _components(me)
    verts = []
    for comp in comps[1:]:
        p = basis[comp]
        if p[:, 2].min() > z_min and p[:, 1].max() < y_max:
            verts.extend(comp)
    return np.array(sorted(verts), dtype=int)


def _signed_summary(ds):
    return {
        'min_signed': float(ds.min()),
        'n_inside': int((ds < 0).sum()),
        'max_depth': float(max(0.0, -float(ds.min()))),
    }


def brow_penetration(obj, key_names=None, brow_verts=None):
    """Signed distance of brow vertices to the (deformed) face skin.

    d = (p - nearest_skin_point) . skin_normal; d < 0 means clipped inside.
    """
    me = obj.data
    basis, disp = get_basis_and_displacements(obj)
    comps = _components(me)
    skin_faces = _main_skin_faces(me, comps[0])
    if brow_verts is None:
        brow_verts = find_brow_verts(obj)

    def check(pos):
        bvh = BVHTree.FromPolygons([tuple(v) for v in pos], skin_faces,
                                   all_triangles=False)
        ds = np.zeros(len(brow_verts), dtype=np.float64)
        for k, i in enumerate(brow_verts):
            loc, nor, fi, dist = bvh.find_nearest(pos[i])
            if loc is None:
                ds[k] = 1.0
            else:
                ds[k] = float((pos[i] - np.array(loc)) @ np.array(nor))
        return ds

    out = {'BASIS': _signed_summary(check(basis))}
    names = list(disp.keys()) if key_names is None else key_names
    for name in names:
        if name not in disp:
            continue
        out[name] = _signed_summary(check(basis + disp[name]))
    return out


def fix_brow_penetration(obj, key_names=None, brow_verts=None,
                         margin=0.0002, tol=0.00005, max_iter=4):
    """Push clipped brow vertices out along the face-skin normal.

    Only keys whose brow min signed distance < -tol are touched; vertices with
    d < margin are moved by (margin - d) * normal iteratively until all brow
    vertices sit at least `margin` in front of the skin. Keys without real
    penetration (within tol) stay byte-identical (keeps direct copies exact).
    """
    me = obj.data
    n = len(me.vertices)
    kbs = me.shape_keys.key_blocks
    basis, disp = get_basis_and_displacements(obj)
    comps = _components(me)
    skin_faces = _main_skin_faces(me, comps[0])
    if brow_verts is None:
        brow_verts = find_brow_verts(obj)
    kbmap = {kb.name: kb for kb in kbs}
    names = [nm for nm in (kbmap.keys() if key_names is None else key_names)
             if nm in disp]

    report = {}
    for name in names:
        pos = basis + disp[name]

        def sd(p):
            bvh = BVHTree.FromPolygons([tuple(v) for v in p], skin_faces,
                                       all_triangles=False)
            ds = np.zeros(len(brow_verts), dtype=np.float64)
            nors = np.zeros((len(brow_verts), 3), dtype=np.float64)
            for k, i in enumerate(brow_verts):
                loc, nor, fi, dist = bvh.find_nearest(p[i])
                if loc is None:
                    ds[k] = 1.0
                    continue
                nors[k] = np.array(nor)
                ds[k] = float((p[i] - np.array(loc)) @ nors[k])
            return ds, nors

        ds, nors = sd(pos)
        before = _signed_summary(ds)
        if ds.min() < -tol:
            for _ in range(max_iter):
                ds, nors = sd(pos)
                need = ds < margin
                if not need.any():
                    break
                pos[brow_verts[need]] += (margin - ds[need])[:, None] * nors[need]
            ds2, _ = sd(pos)
            after = _signed_summary(ds2)
            kbmap[name].data.foreach_set('co', pos.astype(np.float32).ravel())
            report[name] = {'before': before, 'after': after}
        else:
            report[name] = {'before': before, 'after': before}
    me.update()
    return report
