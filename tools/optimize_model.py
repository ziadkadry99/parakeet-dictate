# /// script
# requires-python = ">=3.11,<3.13"
# dependencies = ["onnx==1.23.2", "onnxruntime==1.32.0", "huggingface_hub>=1", "numpy", "sympy"]
# ///
"""Build a faster, more accurate int8 Parakeet encoder for dictation on a CPU.

    uv run tools/optimize_model.py [--source DIR_WITH_FP32_MODEL] [--out DIR]

Downloads the fp32 model (2.5 GB, temporary) unless --source is given and writes ~640 MB to the
folder the app looks in first. Restart the app afterwards; delete the folder to go back.

Compared with the published int8 file:
  - pointwise convolutions become MatMuls, which ONNX Runtime runs much faster in int8; the few
    other convolutions stay fp32 (int8 made them slower and less accurate);
  - padding masks are removed: we always transcribe one unpadded recording (batch size 1 ONLY);
  - shapes that don't depend on the audio length become constants;
  - weights are signed int8 per channel rather than unsigned per tensor, which is the fast path
    on CPUs with VNNI (Intel 11th gen+, AMD Zen 4+). Older CPUs may lose accuracy to saturation.
"""

import argparse
import collections
import os
import shutil
import tempfile
from pathlib import Path

import numpy as np
import onnx
import onnxruntime as rt
from onnx import TensorProto, helper
from onnx import numpy_helper as nh
from onnxruntime.quantization import QuantType, quantize_dynamic

REPO = "istupakov/parakeet-tdt-0.6b-v3-onnx"
FP32_FILES = ["encoder-model.onnx", "encoder-model.onnx.data"]
OTHER_FILES = ["config.json", "vocab.txt", "decoder_joint-model.int8.onnx"]
DEFAULT_OUT = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "ParakeetDictate/models/optimized"
# Inputs that hold shapes, per operator
SHAPE_INPUTS = {"Reshape": [1], "Expand": [1], "Slice": [1, 2], "ConstantOfShape": [0], "Pad": [1],
                "Split": [1], "Unsqueeze": [1]}


def prune(g):
    while True:
        used = {i for n in g.node for i in n.input} | {o.name for o in g.output}
        keep = [n for n in g.node if any(o in used for o in n.output)]
        if len(keep) == len(g.node):
            break
        del g.node[:]
        g.node.extend(keep)
    used = {i for n in g.node for i in n.input}
    keep = [i for i in g.initializer if i.name in used]
    del g.initializer[:]
    g.initializer.extend(keep)


def pointwise_convs_to_matmul(g) -> int:
    init = {i.name: i for i in g.initializer}
    nodes, count = [], 0
    for n in g.node:
        w = init.get(n.input[1]) if n.op_type == "Conv" else None
        group = next((a.i for a in n.attribute if a.name == "group"), 1)
        if w is None or len(w.dims) != 3 or w.dims[2] != 1 or group != 1:
            nodes.append(n)
            continue
        p = n.output[0] + "_pw"
        g.initializer.append(nh.from_array(nh.to_array(w)[:, :, 0].T.copy(), p + "_W"))
        nodes += [
            helper.make_node("Transpose", [n.input[0]], [p + "a"], p + "_t1", perm=[0, 2, 1]),
            helper.make_node("MatMul", [p + "a", p + "_W"], [p + "b"], p + "_mm"),
        ]
        last = p + "b"
        if len(n.input) > 2 and n.input[2]:
            nodes.append(helper.make_node("Add", [last, n.input[2]], [p + "c"], p + "_add"))
            last = p + "c"
        nodes.append(helper.make_node("Transpose", [last], [n.output[0]], p + "_t2", perm=[0, 2, 1]))
        count += 1
    del g.node[:]
    g.node.extend(nodes)
    prune(g)
    return count


def remove_padding_masks(g) -> int:
    replaced = {}
    for n in list(g.node):
        if n.op_type == "Where" and ("self_attn" in n.name or "/conv/" in n.name):
            replaced[n.output[0]] = n.input[2]
            g.node.remove(n)
    for n in g.node:
        for i, name in enumerate(n.input):
            while name in replaced:
                name = replaced[name]
            n.input[i] = name
    prune(g)
    return len(replaced)


def run(path, lengths, outputs=None):
    o = rt.SessionOptions()
    if outputs:
        o.graph_optimization_level = rt.GraphOptimizationLevel.ORT_DISABLE_ALL
    s = rt.InferenceSession(str(path), o, providers=["CPUExecutionProvider"])
    return [
        s.run(outputs, {
            "audio_signal": np.random.default_rng(0).normal(size=(1, 128, t)).astype(np.float32),
            "length": np.array([t], np.int64),
        })
        for t in lengths
    ]


def fold_shapes(model, probe_path) -> int:
    """Run at several lengths; shapes that never change become constants (one varying dim: -1)."""
    g = model.graph
    const = {o for n in g.node if n.op_type == "Constant" for o in n.output} | {i.name for i in g.initializer}
    wanted = sorted({
        n.input[i] for n in g.node for i in SHAPE_INPUTS.get(n.op_type, [])
        if len(n.input) > i and n.input[i] and n.input[i] not in const
    })
    probe = onnx.load(probe_path, load_external_data=False)
    probe.graph.output.extend(helper.make_tensor_value_info(w, TensorProto.INT64, None) for w in wanted)
    probe_file = probe_path.with_name("probe.onnx")
    onnx.save(probe, probe_file)
    runs = run(probe_file, (203, 500, 731), wanted)
    values = {w: [r[i] for r in runs] for i, w in enumerate(wanted)}
    new, count = {}, 0
    for n in g.node:
        for i in SHAPE_INPUTS.get(n.op_type, []):
            v = values.get(n.input[i]) if len(n.input) > i else None
            if v is None or len({x.shape for x in v}) > 1:
                continue
            varies = np.any([x != v[0] for x in v], axis=0)
            c = np.array(v[0]).copy()
            if varies.any():
                if n.op_type != "Reshape" or varies.sum() != 1 or (c == -1).any():
                    continue
                c[varies] = -1
            name = f"k_{n.op_type}_{i}_{c.tolist()}"
            new[name] = c
            n.input[i] = name
            count += 1
    g.initializer.extend(nh.from_array(c, name) for name, c in new.items())
    prune(g)
    return count


def save(model, folder: Path) -> Path:
    folder.mkdir()
    path = folder / "encoder-model.onnx"
    onnx.save(model, path, save_as_external_data=True, location="encoder-model.onnx.data")
    return path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", type=Path, help="folder with the fp32 encoder-model.onnx(.data)")
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = ap.parse_args()
    from huggingface_hub import hf_hub_download

    args.out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.out.parent, ignore_cleanup_errors=True) as tmp:
        tmp = Path(tmp)
        source = args.source or tmp / "fp32"
        if args.source is None:
            for f in FP32_FILES:
                hf_hub_download(REPO, f, local_dir=source)
        model = onnx.load(source / "encoder-model.onnx")
        counts = collections.OrderedDict()
        counts["convolutions converted"] = pointwise_convs_to_matmul(model.graph)
        counts["masks removed"] = remove_padding_masks(model.graph)
        step1 = save(model, tmp / "step1")
        model = onnx.load(step1)
        counts["shapes folded"] = fold_shapes(model, step1)
        step2 = save(model, tmp / "step2")
        del model
        print(dict(counts))
        if not all(counts.values()):
            raise SystemExit("The model's structure has changed; nothing was installed")

        lengths = (160, 416, 1000)
        for (a, alen), (b, blen) in zip(run(source / "encoder-model.onnx", lengths), run(step2, lengths)):
            if alen != blen or np.abs(a - b).max() > 1e-4:
                raise SystemExit("The rewritten model's output differs from the original; nothing was installed")
        print("Rewritten graph matches the original")

        out = tmp / "out"
        out.mkdir()
        quantize_dynamic(
            step2, out / "encoder-model.int8.onnx", op_types_to_quantize=["MatMul"],
            weight_type=QuantType.QInt8, per_channel=True,
            extra_options={"MatMulConstBOnly": True, "DefaultTensorType": TensorProto.FLOAT},
        )
        for f in OTHER_FILES:
            shutil.copyfile(hf_hub_download(REPO, f, local_dir=tmp / "hf"), out / f)
        if args.out.exists():
            shutil.rmtree(args.out)
        out.rename(args.out)
    print("Wrote", args.out)


if __name__ == "__main__":
    main()
