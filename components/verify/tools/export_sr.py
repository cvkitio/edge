"""Build-time only: turn Real-ESRGAN's compact x4 model (realesr-general-x4v3, BSD-3-Clause, xinntao/Real-ESRGAN)
into ONNX so the console can run it with onnxruntime and no torch.

    python tools/export_sr.py realesr-general-x4v3.pth sr-x4.onnx

SRVGGNetCompact, as in basicsr/archs/srvgg_arch.py: conv + PReLU x (num_conv + 1), conv to 3*4*4 channels,
pixel shuffle, plus a nearest-neighbour upsample of the input.
"""

import sys

import torch
from torch import nn
from torch.nn import functional as F


class SRVGGNetCompact(nn.Module):
    def __init__(self, num_in_ch=3, num_out_ch=3, num_feat=64, num_conv=32, upscale=4):
        super().__init__()
        self.upscale = upscale
        self.body = nn.ModuleList([nn.Conv2d(num_in_ch, num_feat, 3, 1, 1), nn.PReLU(num_parameters=num_feat)])
        for _ in range(num_conv):
            self.body.append(nn.Conv2d(num_feat, num_feat, 3, 1, 1))
            self.body.append(nn.PReLU(num_parameters=num_feat))
        self.body.append(nn.Conv2d(num_feat, num_out_ch * upscale * upscale, 3, 1, 1))
        self.upsampler = nn.PixelShuffle(upscale)

    def forward(self, x):
        out = x
        for layer in self.body:
            out = layer(out)
        return self.upsampler(out) + F.interpolate(x, scale_factor=self.upscale, mode="nearest")


def main() -> None:
    src, dst = sys.argv[1], sys.argv[2]
    m = SRVGGNetCompact()
    state = torch.load(src, map_location="cpu", weights_only=True)
    m.load_state_dict(state.get("params", state))
    m.eval()
    x = torch.rand(1, 3, 64, 64)
    torch.onnx.export(m, x, dst, input_names=["image"], output_names=["out"], opset_version=17,
                      dynamic_axes={"image": {2: "h", 3: "w"}, "out": {2: "h4", 3: "w4"}}, dynamo=False)
    print("wrote", dst)


if __name__ == "__main__":
    main()
