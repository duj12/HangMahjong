"""Mortal 网络定义（从 MahjongCopilot/bot/local/model.py 移植，v4 兼容 + policy GN/CategoricalPolicy）。

懒 import torch；只在 available()（torch+riichi 均在）时才被 engine/adviser 加载。
改动点相对上游：Brain 支持 Norm="GN"（policy 网用 GroupNorm，v4 网用 BatchNorm，二者不能混）；
CategoricalPolicy（AWR policy 头）一并移植；顶层 import 走 try libriichi / riichi。
"""
#pylint:disable=no-member, C0115, C0116
from __future__ import annotations

from functools import partial
from typing import Optional, Tuple, Union

import torch
from torch import nn
from torch import Tensor

try:
    import libriichi
except Exception:  # noqa: BLE001
    import riichi as libriichi


def _obs_shape(version):
    return libriichi.consts.obs_shape(version)


def _action_space():
    return libriichi.consts.ACTION_SPACE


class ChannelAttention(nn.Module):
    def __init__(self, channels, ratio=16, actv_builder=nn.ReLU, bias=True):
        super().__init__()
        self.shared_mlp = nn.Sequential(
            nn.Linear(channels, channels // ratio, bias=bias),
            actv_builder(),
            nn.Linear(channels // ratio, channels, bias=bias),
        )
        if bias:
            for mod in self.modules():
                if isinstance(mod, nn.Linear):
                    nn.init.constant_(mod.bias, 0)

    def forward(self, x):
        avg_out = self.shared_mlp(x.mean(-1))
        max_out = self.shared_mlp(x.amax(-1))
        weight = (avg_out + max_out).sigmoid()
        x = weight.unsqueeze(-1) * x
        return x


class ResBlock(nn.Module):
    def __init__(self, channels, *, norm_builder=nn.Identity, actv_builder=nn.ReLU,
                 pre_actv=False):
        super().__init__()
        self.pre_actv = pre_actv
        if pre_actv:
            self.res_unit = nn.Sequential(
                norm_builder(), actv_builder(),
                nn.Conv1d(channels, channels, kernel_size=3, padding=1, bias=False),
                norm_builder(), actv_builder(),
                nn.Conv1d(channels, channels, kernel_size=3, padding=1, bias=False),
            )
        else:
            self.res_unit = nn.Sequential(
                nn.Conv1d(channels, channels, kernel_size=3, padding=1, bias=False),
                norm_builder(), actv_builder(),
                nn.Conv1d(channels, channels, kernel_size=3, padding=1, bias=False),
                norm_builder(),
            )
            self.actv = actv_builder()
        self.ca = ChannelAttention(channels, actv_builder=actv_builder, bias=True)

    def forward(self, x):
        out = self.res_unit(x)
        out = self.ca(out)
        out = out + x
        if not self.pre_actv:
            out = self.actv(out)
        return out


class ResNet(nn.Module):
    def __init__(self, in_channels, conv_channels, num_blocks, *, norm_builder=nn.Identity,
                 actv_builder=nn.ReLU, pre_actv=False):
        super().__init__()
        blocks = []
        for _ in range(num_blocks):
            blocks.append(ResBlock(conv_channels, norm_builder=norm_builder,
                                   actv_builder=actv_builder, pre_actv=pre_actv))
        layers = [nn.Conv1d(in_channels, conv_channels, kernel_size=3, padding=1, bias=False)]
        if pre_actv:
            layers += [*blocks, norm_builder(), actv_builder()]
        else:
            layers += [norm_builder(), actv_builder(), *blocks]
        layers += [
            nn.Conv1d(conv_channels, 32, kernel_size=3, padding=1),
            actv_builder(),
            nn.Flatten(),
            nn.Linear(32 * 34, 1024),
        ]
        self.net = nn.Sequential(*layers)

    def forward(self, x):
        return self.net(x)


class Brain(nn.Module):
    """ResNet 主干。v3|v4 默认 BatchNorm(eps=1e-3)；Norm='GN' 时（policy 网）GroupNorm。"""

    def __init__(self, *, conv_channels, num_blocks, is_oracle=False, version=1,
                 Norm="BN"):
        super().__init__()
        self.is_oracle = is_oracle
        self.version = version

        in_channels = _obs_shape(version)[0]
        if is_oracle:
            in_channels += libriichi.consts.oracle_obs_shape(version)[0]

        norm_builder = partial(nn.BatchNorm1d, conv_channels, momentum=0.01)
        actv_builder = partial(nn.Mish, inplace=True)
        pre_actv = True

        if version == 1:
            actv_builder = partial(nn.ReLU, inplace=True)
            pre_actv = False
            self.latent_net = nn.Sequential(nn.Linear(1024, 512), nn.ReLU(inplace=True))
            self.mu_head = nn.Linear(512, 512)
            self.logsig_head = nn.Linear(512, 512)
        elif version in (2, 3, 4):
            if Norm == "GN":
                norm_builder = partial(nn.GroupNorm, num_channels=conv_channels,
                                       num_groups=32, eps=1e-3)
            else:
                norm_builder = partial(nn.BatchNorm1d, conv_channels, momentum=0.01,
                                       eps=1e-3)
        else:
            raise ValueError(f'Unexpected version {version}')

        self.encoder = ResNet(in_channels=in_channels, conv_channels=conv_channels,
                              num_blocks=num_blocks, norm_builder=norm_builder,
                              actv_builder=actv_builder, pre_actv=pre_actv)
        self.actv = actv_builder()
        self._freeze_bn = False

    def forward(self, obs, invisible_obs: Optional[Tensor] = None):
        if self.is_oracle:
            assert invisible_obs is not None
            obs = torch.cat((obs, invisible_obs), dim=1)
        phi = self.encoder(obs)
        if self.version == 1:
            latent_out = self.latent_net(phi)
            return self.mu_head(latent_out), self.logsig_head(latent_out)
        if self.version in (2, 3, 4):
            return self.actv(phi)
        raise ValueError(f'Unexpected version {self.version}')


def orthogonal_init(layer, gain=1.0):
    nn.init.orthogonal_(layer.weight, gain=gain)
    nn.init.constant_(layer.bias, 0)


class CategoricalPolicy(nn.Module):
    """policy/mortal.pth 的 AWR 策略头：masked softmax 概率。"""

    def __init__(self):
        super().__init__()
        self.fc1 = nn.Linear(1024, 256)
        self.fc2 = nn.Linear(256, _action_space())
        orthogonal_init(self.fc1)
        orthogonal_init(self.fc2)

    def forward(self, phi, mask):
        phi = torch.tanh(self.fc1(phi))
        phi = self.fc2(phi).masked_fill(~mask, -torch.inf)
        return torch.softmax(phi, dim=-1)


class DQN(nn.Module):
    """v4 full 网的 DQN 头：v + advantage → masked Q。"""

    def __init__(self, *, version=1):
        super().__init__()
        self.version = version
        if version == 1:
            self.v_head = nn.Linear(512, 1)
            self.a_head = nn.Linear(512, _action_space())
        elif version in (2, 3):
            hidden_size = 512 if version == 2 else 256
            self.v_head = nn.Sequential(nn.Linear(1024, hidden_size), nn.Mish(inplace=True),
                                        nn.Linear(hidden_size, 1))
            self.a_head = nn.Sequential(nn.Linear(1024, hidden_size), nn.Mish(inplace=True),
                                        nn.Linear(hidden_size, _action_space()))
        elif version == 4:
            self.net = nn.Linear(1024, 1 + _action_space())
            nn.init.constant_(self.net.bias, 0)
        else:
            raise ValueError(f'Unexpected version {version}')

    def forward(self, phi, mask):
        if self.version == 4:
            v, a = self.net(phi).split((1, _action_space()), dim=-1)
        else:
            v = self.v_head(phi)
            a = self.a_head(phi)
        a_sum = a.masked_fill(~mask, 0.).sum(-1, keepdim=True)
        mask_sum = mask.sum(-1, keepdim=True)
        a_mean = a_sum / mask_sum
        q = (v + a - a_mean).masked_fill(~mask, -torch.inf)
        return q
