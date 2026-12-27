---
name: face-shapekey-synthesis
description: 按参考脸部网格（如 Component 2 Face）的语义形态键，在目标脸部网格（如 R3LaiyaMd010031Face）上从原有形态键复制/合并/混合生成同名形态键；优先直接复制现有键（权重 1.0）、左右成对键按 1.0+1.0 合并、缺失的忽略；生成后执行眼睛闭合校验（眼裂边界环上下眼睑间距，而非最大位移）与眉毛穿模校验（眉毛对脸部皮肤 BVH 有符号距离），并把穿模的眉毛沿皮肤法线拉出脸部。
description_zh: 按参考脸部网格（如 Component 2 Face）的语义形态键，在目标脸部网格（如 R3LaiyaMd010031Face）上从原有形态键复制/合并/混合生成同名形态键；优先直接复制现有键（权重 1.0）、左右成对键按 1.0+1.0 合并、缺失的忽略；生成后执行眼睛闭合校验（眼裂边界环上下眼睑间距，而非最大位移）与眉毛穿模校验（眉毛对脸部皮肤 BVH 有符号距离），并把穿模的眉毛沿皮肤法线拉出脸部。当用户要求按某网格的形态键为另一网格补齐表情形态键、复制/合并/混合形态键、检查眼睛是否真正闭合、检查眉毛是否穿模并修复时使用。
---

# 脸部语义形态键合成（复制/合并/混合 + 闭眼/穿模校验）

把参考脸部网格（如 `Component 2 Face`，带 `E_Close`、`B_Anger`、`M_O` 等语义键）的形态键，按名称在目标脸部网格（如 `R3LaiyaMd010031Face`，只有 `eyebrow01..12`、`eye01..12`、`mouth01..27`、`tseyebrow01`、`tseye01..04`、`tsmouth01..03` 等编号键）上合成出来。合成结果必须**视觉上真的生效**（眼睛要闭合、眉毛不能穿进脸里），不能只看位移幅度。

## 适用场景

- 目标网格的原有形态键是编号/无明确语义的，参考网格有完整语义命名键，需要把语义键“移植”到目标上
- 用户要求“按 XX 的形态键增加，从原本的形态键中复制、合并、混合而成，实在缺失的忽略”
- 用户反馈“闭眼键连眼睛都没闭合”“眉毛穿模穿过脸部”等问题，需要加校验规则并修复

## 核心原则

1. **语义优先，尽量直接复用现有键**
   - 有直接对应键 → **直接复制（权重 1.0）**，不要按幅度打折。例：`E_Close`=eye01、`E_Smile_L`=eye02、`E_Smile_R`=eye03、`E_Stare`=eye06、`E_Anger`=eye09、`E_Sad`=eye10、`E_Focus`=eye11、`E_Insipid`=eye08。
   - 左右成对键覆盖完整表情 → **1.0+1.0 合并**。例：`B_Anger`=eyebrow01+02、`B_Happy`/`B_Up_Add`=eyebrow07+08、`B_Sad`=eyebrow03+04、`B_Down_Add`=eyebrow09+10、`B_AH_R`=eyebrow02+eyebrow07（右半下压 + 左半上抬）、`B_AH_L`=eyebrow01+eyebrow08、`E_Blephar`=eye04+eye05。
   - 单侧键对应单侧表情 → 直接复制对应侧键：`M_Smile_R`=mouth19、`M_Smile_L`=mouth18、`M_Ennui_R`=mouth17、`M_Ennui_L`=mouth16、`P_M_R_Add`=mouth21、`P_M_L_Add`=mouth20、`P_M_ZR_Add`=mouth14、`P_M_ZL_Add`=mouth13、`P_M_RMove_Add`=mouth27、`P_M_LMove_Add`=mouth26、`S_29`=mouth16+mouth19、`S_30`=mouth17+mouth18。
   - 只有确实没有直接对应键时才混合（如 `B_Cheerful`=0.5*(eyebrow03+04)+0.5*(eyebrow07+08)、`B_Flat`=(eyebrow05+06)+0.5*(eyebrow09+10)、`S_20`=0.5*(eyebrow01+02)+0.5*(eyebrow07+08)），权重不能小到表情失效。
   - 目标缺少对应控制（脸颊 C_*、鼻子 P_Nose_*、眼球 L_*/R_*/Pupil_*、纯眉内收 B_Inside_Add、强前伸 S_09、单顶点 S_21/22/23、S_28、P_M_MidPoint_Add 等）→ 忽略。
   - 注意左右约定：源命名 `L` = +x 侧、`R` = -x 侧；目标编号键一般奇数 = +x = L、偶数 = -x = R（使用前先验证）。
2. **权重拟合要防共线性**
   - 目标眉毛/眼睛/嘴部键常存在近线性相关（如上抬 eyebrow07/08、下压 eyebrow09/10、前推 eyebrow11/12 三者几乎共面），逐顶点 NNLS 会给出 100+ 权重互相抵消。必须按语义分组、限制候选列、加 ridge/L1 正则，并按**位移加权的区域均值描述子**（左右×上下×内外分区）拟合，避免被口腔内部/牙齿等低位移顶点带偏。
   - 单列直接复制类键直接取 1.0，不参与拟合。
3. **眼睛闭合校验（看眼裂间距，不看最大位移）**
   - 从脸部主连通分量（最大连通块）提取边界边环（只被 1 个多边形使用的边），筛出位于眼区的环（如 z∈[1.36,1.41]、|x|∈[0.008,0.06]）→ 左右各一条上/下眼睑边缘环。
   - 以环的 z 中位线把环顶点分为上睑/下睑，变形后计算：眼中心列（|x-cx|<0.006）的垂直间距 `gap = min(z_upper) - max(z_lower)`，以及上下睑最小 3D 距离 `mindist`，并算闭合率 `1 - gap/gap_rest`。
   - 判定：`E_Close` 这类闭眼键要求 `gap` 接近 0（<0.001，闭合率 >90%）；若权重打折导致 gap 仍大（如 0.56×eye01 时 gap≈9mm），说明没闭上，应改为直接复制或提高权重。本任务结果：BASIS gap=0.01653；eye01/E_Close gap=0.00074、mindist=0.00049（已闭合）；eye02/eye03/E_Smile_L/R gap=0.00270（单侧闭合 84%）。
4. **眉毛穿模校验与拉出修复**
   - 眉毛几何 = 脸部主连通分量之外、位于眉区的连通块（如 z_min>1.40、y_max<-0.015，共 176 顶点）；脸部皮肤 = 主连通分量。
   - 用**该形态键变形后的皮肤位置**建 BVH，对每个眉毛顶点求最近点与法线，有符号距离 `d=(p-loc)·normal`；`d<0` 即穿进皮肤。静止 Basis 时眉毛在皮肤前方约 0.1~0.7mm（最小 ~0.0001）。
   - 修复：若 `d_min < -tol`（tol=0.00005，避免因 0.03mm 级原始键误差破坏直接复制），对 `d < margin`（margin=0.0002）的眉毛顶点沿皮肤法线推出 `(margin-d)·normal`，迭代 3~4 次后写回该键。不要对未穿模的键做任何改动（否则会破坏直接复制的数据一致性）。
   - 本任务中 `S_10`（全眉后移 2mm，穿模 1.95mm/176 点）、`S_20`（0.75mm/78 点）、`S_18`（0.36mm/19 点）、`B_Cheerful`（0.28mm/28 点）经修复后 min_signed 均 ≥0.0002、无穿模点；`E_Close` 与 eye01 的 -0.03mm/6 点属于原始键自身误差，按 tol 忽略并保持与 eye01 完全一致。
5. **不改原键、可回退**
   - 只写新建键（或本次新建的键）；原键数据不动；新键 `value=0`、`slider_min=0`、`slider_max=1`、相对 `Basis`；完成后把 `active_shape_key_index` 切回 0（Basis）。

## 输入与前置检查

1. 确认目标物体与参考物体名称（如 `R3LaiyaMd010031Face` / `Component 2 Face`），两者都已有 Basis 与相对形态键；记录各自 key block 列表与顺序。
2. 确认两物体世界变换与坐标约定（本任务源物体有 x 偏移 -0.2067，需要对齐后再做最近点映射；+x = L，-x = R）。
3. 确认目标物体的网格连通块结构：主皮肤连通块 + 眉毛/睫毛/眼球/口腔等独立小块；记录各块包围盒用于识别眉毛、眼环、嘴部。
4. 确认参考物体上哪些键位移为 0（如 L_*/R_*/Pupil_* 在脸部网格上无位移）→ 直接忽略。

## 执行流程

1. **加载脚本**：`skill/face-shapekey-synthesis/scripts/face_shapekey_synth.py`（Blender MCP `execute_blender_code` 里 `exec(open(path, encoding='utf-8').read())` 或 `blender --background --python`）。
2. **读取位移场**：`basis, disp = get_basis_and_displacements(target_obj)`，得到每个目标键相对 Basis 的 N×3 位移。
3. **定义配方并写入**：`apply_recipes(target_obj, recipes)`，其中 `recipes = {新键名: [(目标键名, 权重), ...]}`；新键坐标 = `basis + Σ w·disp[键]`。配方按“核心原则 1”填写：直接复制用 `[(键,1.0)]`，左右合并用 `[(左键,1.0),(右键,1.0)]`，混合才用非 1 权重。
4. **眉毛穿模检查与修复**：
   - `brow_penetration(obj, new_key_names)` 输出每个新键的 `min_signed / n_inside / max_depth`
   - `fix_brow_penetration(obj, new_key_names, margin=0.0002, tol=0.00005)` 对穿模键沿皮肤法线拉出并返回 before/after
   - 复检确认所有新键 `min_signed >= 0.0001`（或仅剩 ≤0.05mm 的原始键复制误差）
5. **眼睛闭合检查**：
   - `loops = find_eye_loops(obj)` 自动提取左右眼裂边界环
   - `eye_closure_metrics(obj, eye_key_names, loops)` 输出每个键左右眼的 `gap / mindist / closure`
   - 闭眼类键不达标时：改回直接复制原有关闭键，或提高权重/混入更强闭眼键（如 eye01、eye02/eye03、tseye02/03），直到 gap 足够小
6. **收尾**：`set_active_basis(obj)`；确认所有新键 value=0、原键未被改动。

## 验证指标

- 新键数量、名称、顺序与参考网格一致（跳过项有记录）
- 直接复制类键：与目标原键数据 `np.allclose` 完全一致（如 E_Close==eye01、E_Smile_L==eye02、E_Smile_R==eye03）
- 眼闭合：`E_Close` gap≈0.00074（闭合率 95.5%）、mindist≈0.00049；`E_Smile_L/R` gap≈0.0027（单侧闭合 84%）
- 眉毛穿模：所有新键 `min_signed >= 0.0001`（修复后 4 个键均为 +0.0002，n_inside=0）
- 形态键值全部为 0、active_shape_key_index=0（Basis）

## 本任务配方示例（R3LaiyaMd010031Face ← Component 2 Face，共 72 键）

- 眉：B_Anger=eb01+02；B_Happy=eb07+08；B_Cheerful=0.5(eb03+04)+0.5(eb07+08)；B_Sad=eb03+04；B_Flat=eb05+06+0.5(eb09+10)；B_AH_R=eb02+eb07；B_AH_L=eb01+eb08；B_Up_Add=eb07+08；B_Down_Add=eb09+10；S_10=2.16(eb07+08)+2.69(eb09+10)（合成后全眉后移，已按穿模规则拉回贴脸）；S_20=0.5(eb01+02)+0.5(eb07+08)
- 眼：E_Stare=eye06；E_Close=eye01；E_Smile_R=eye03；E_Smile_L=eye02；E_Anger=eye09；E_Sad=eye10；E_Focus=eye11；E_Insipid=eye08；E_Blephar=eye04+05；S_18=eb07×0.57+eb03×0.44+eye06×0.19+eye03×0.42+eye12×1.29+eye10×0.82+tseye04×0.03（左右不对称，已按穿模规则修眉）；S_19=eye06
- 口型：Aa=mouth05；A/E/M_A/M_Scared=mouth01；I=mouth15；U/M_Nutcracker/P_M_UpDownView_Add=mouth04；O=mouth10+mouth04；M_O/S_12=mouth10+mouth05；M_Laugh/S_02=tsmouth03；M_Anger=mouth10；M_Trapezoid=mouth09；M_ScaredTooth/S_11=mouth08；M_Smile_R/L=mouth19/18；M_Ennui_R/L=mouth17/16；M_OpenSmall/S_08/P_M_Scale_Add=mouth22+23；P_M_R_Add/L_Add=mouth21/20；P_M_ZR_Add/ZL_Add=mouth14/13；P_M_Up_Add/S_24/S_26=mouth24；P_M_Down_Add/S_25=mouth25；P_M_RMove_Add/LMove_Add=mouth27/26；S_01=mouth05；S_03=0.13*mouth07+0.35*tsmouth01+0.10*mouth24；S_04/S_05/S_14/S_15/S_17=mouth16+17；S_06/S_07=0.4(mouth13+14)+0.15*mouth06；S_13=mouth13+14+0.5*mouth05；S_16=mouth18+19；S_27=mouth09+0.5*mouth25；S_29=mouth16+mouth19；S_30=mouth17+mouth18
- 忽略：C_ZR_Face/C_ZL_Face/C_Down_Face/C_Up_Face/C_M_Distant、P_Nose_Up/Down、B_Inside_Add、S_09、S_21/S_22/S_23、S_28、P_M_MidPoint_Add、L_*/R_*/Pupil_*（零位移）

## 眼部网格补充（Component 7 Eye → R3LaiyaMd010031Eye）

- 眼球/瞳孔网格上参考网格只有 `Pupil_Up/Down/L/R/Scale`（及眼睑条带的 `E_Stare`）有非零位移，其余 ~100 个脸部表情键在该网格位移为 0 → 按规则忽略（与脸部网格跳过 L_*/R_*/Pupil_* 同理）。
- 目标网格原有键为 `pupil01..13`、`tspupil01/02`，直接对应关系：
  - `Pupil_Up`=pupil01（上移 +z）、`Pupil_Down`=pupil02（下移 -z）
  - `Pupil_L`=pupil03（双眼 +x）、`Pupil_R`=pupil04（双眼 -x）
  - `Pupil_Scale`=pupil09（径向缩放；源 scale≈-0.74，目标 pupil09≈-0.54，径向残差 0.03~0.07）
  - 目标缺少眼睑/睫毛条带几何 → `E_Stare` 忽略；目标独有的 pupil05~08（单眼内外转）、pupil10（高光块上移）、pupil11~13、tspupil01/02 在参考网格无对应，不新增。
- 校验：眼球网格无眼裂边界环/眉毛几何，眼闭合与眉毛穿模规则不适用；改为核对瞳孔位移方向/幅度（源/目标 mean_dir 一致，如 Up≈(0,-0.0014,+0.0085)、Down≈(0,+0.0022,-0.0117)、L/R≈±0.0071）以及直接复制键数据完全一致。

## 已知限制与经验

- 不同角色脸部拓扑/比例不同，逐顶点最近点映射只能用于区域级方向/幅度参考；关键键以“语义 + 直接复制/成对合并”为准。
- 不能对未穿模的新键做全局法线推出：静止眉毛离皮肤只有 0.1~0.7mm，统一推到 0.2mm 会破坏直接复制键与原键的一致性。
- 目标形态键存在近共线方向（上/下/前推）时，纯最小二乘会得到巨大抵消权重，必须加正则或直接限定配方。
- 闭眼键的验收看眼裂边界环 gap/mindist，不看最大位移；位移大但方向分散的键可能根本没闭眼。
