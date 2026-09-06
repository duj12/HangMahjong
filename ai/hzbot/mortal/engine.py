"""MortalEngine + get_engine：按 checkpoint config 定尺寸装载（懒 import torch）。

- variant="v4"：Brain(BatchNorm) + DQN(version4)，读 state['mortal']+['current_dqn']。
- variant="policy"：Brain(GroupNorm) + CategoricalPolicy，读 state['mortal']+['policy_net']。
两者 obs 相同 [C=obs_shape(version), 34]，动作空间 46。norm 不可混（BN 有 running stats，
GN 无）→ variant 必须与文件匹配（smart4 臂 v4 / smart4p 臂 policy）。
react_batch 签名与上游一致（libriichi.mjai.Bot 调用方约定）。另支持 pool_axes 注入：
adviser 在喂“触发事件”前把候选（axis 集合）设在引擎上，本引擎的 argmax 只在池内取，
从而让 Bot 输出的 dahai 一定落在我们的同向听候选池里。
"""
from __future__ import annotations

import os
from typing import Optional

import numpy as np
import torch

from hzbot.mortal.model import Brain, CategoricalPolicy, DQN

_DEVICE_ENV = "HZ_MORTAL_DEVICE"


def _resolve_device():
    if torch.cuda.is_available():
        return torch.device("cuda")
    if os.environ.get(_DEVICE_ENV, "").lower() == "mps" and torch.backends.mps.is_available():
        return torch.device("mps")
    return torch.device("cpu")


class MortalEngine:
    """与上游 MortalEngine 接口兼容；额外字段 pool_axes / last_* 供顾问抓 obs/Q。"""

    def __init__(self, brain, head, *, version, device=None, is_oracle=False,
                 variant="v4", name="mortal", enable_amp=False,
                 enable_quick_eval=False, enable_rule_based_agari_guard=False,
                 stochastic_latent=False):
        self.engine_type = "mortal"
        self.device = device or _resolve_device()
        self.brain = brain.to(self.device).eval()
        self.head = head.to(self.device).eval()
        self.is_oracle = is_oracle
        self.version = version
        self.variant = variant
        self.enable_amp = enable_amp
        self.enable_quick_eval = enable_quick_eval
        self.enable_rule_based_agari_guard = enable_rule_based_agari_guard
        self.stochastic_latent = stochastic_latent
        self.name = name
        self.pool_axes: Optional[list] = None   # 顾问注入：只在池内取 argmax
        self.last_obs = None
        self.last_q = None
        self.last_mask = None

    # ---- libriichi.mjai.Bot 调用的前向 ----
    def react_batch(self, obs, masks, invisible_obs):
        with torch.inference_mode():
            return self._react_batch(obs, masks, invisible_obs)

    def _react_batch(self, obs, masks, invisible_obs):
        ob = torch.as_tensor(np.stack(obs, axis=0), device=self.device)
        mk = torch.as_tensor(np.stack(masks, axis=0), device=self.device)
        if self.version == 1:
            mu, logsig = self.brain(ob, invisible_obs)
            latent = mu                      # 确定性评估
            q_out = self.head(latent, mk)
        else:
            phi = self.brain(ob)
            q_out = self.head(phi, mk)       # v4: masked Q；policy: masked softmax 概率
        self.last_obs = ob[0].cpu().numpy()
        self.last_q = q_out[0].cpu().tolist()
        self.last_mask = mk[0].cpu().tolist()

        actions = []
        for i in range(ob.shape[0]):
            row = q_out[i]
            pool = self.pool_axes
            if pool:
                avail = [j for j in pool if int(mk[i, j]) > 0 and j < row.numel()]
                idx = max(avail, key=lambda j: float(row[j])) if avail else int(row.argmax())
            else:
                idx = int(row.argmax())
            actions.append(idx)
        return actions, q_out.tolist(), mk.tolist(), [True] * ob.shape[0]


def get_engine(model_path: str, variant="v4", device=None) -> MortalEngine:
    """从 config 定尺寸构建引擎。variant ∈ {"v4","policy"}（决定 norm 与读哪个 head 权重）。"""
    device = device or _resolve_device()
    st = torch.load(model_path, map_location="cpu", weights_only=False)
    cfg = st["config"]
    version = cfg["control"].get("version", 1)
    cc = cfg["resnet"]["conv_channels"]
    nb = cfg["resnet"]["num_blocks"]

    norm = "GN" if variant == "policy" else "BN"
    brain = Brain(version=version, conv_channels=cc, num_blocks=nb, Norm=norm).eval()
    if variant == "v4":
        head = DQN(version=version).eval()
        head.load_state_dict(st["current_dqn"])
        name = "mortal-v4"
    elif variant == "policy":
        head = CategoricalPolicy().eval()
        head.load_state_dict(st["policy_net"])
        name = "mortal-policy"
    else:
        raise ValueError(f"unknown variant {variant}")
    brain.load_state_dict(st["mortal"])

    eng = MortalEngine(brain, head, version=version, device=device,
                       variant=variant, name=name)
    return eng
