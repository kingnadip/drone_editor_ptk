"""Pretrained CNN + temporal model suite for drone-footage shot quality.

Input tensor: [batch, sequence, 3, 224, 224], ImageNet-normalized RGB.
Output logits: [batch, 2] with classes [bad, good].

Architectures:
- cnn_gru: MobileNetV3-Small frame encoder + GRU (fast default)
- lrcn_lstm: MobileNetV3-Small + LSTM (LRCN)
- convlstm: MobileNetV3 feature maps + ConvLSTM (spatial-temporal)
- cnn3d_gru: CNN frame maps + temporal 3D convolution + GRU
- cnn_transformer: CNN features + Transformer encoder
"""
from __future__ import annotations

from typing import Iterable

ARCHITECTURE_LABELS = {
    "cnn_gru": "CNN–GRU (MobileNetV3 + GRU)",
    "lrcn_lstm": "LRCN / CNN–LSTM (MobileNetV3 + LSTM)",
    "convlstm": "ConvLSTM (spatial-temporal)",
    "cnn3d_gru": "3D CNN + GRU hybrid",
    "cnn_transformer": "CNN–Transformer hybrid",
}
DEFAULT_ARCHITECTURE = "cnn_gru"
SEQUENCE_LENGTH = 8
INPUT_SIZE = 224


def available_architectures() -> list[dict[str, str]]:
    return [{"id": key, "label": value} for key, value in ARCHITECTURE_LABELS.items()]


def build_model(architecture: str = DEFAULT_ARCHITECTURE, *, pretrained: bool = True,
                sequence_length: int = SEQUENCE_LENGTH, num_classes: int = 2):
    """Build a selectable temporal classifier using a pretrained MobileNetV3 CNN.

    Imports torch/torchvision only when invoked, so runtime application imports do
    not require the optional training stack.
    """
    if architecture not in ARCHITECTURE_LABELS:
        raise ValueError(f"Arsitektur tidak dikenal: {architecture}")
    if sequence_length < 4 or sequence_length > 16:
        raise ValueError("sequence_length harus antara 4 dan 16 frame")

    import torch
    from torch import nn
    from torchvision.models import MobileNet_V3_Small_Weights, mobilenet_v3_small

    weights = MobileNet_V3_Small_Weights.DEFAULT if pretrained else None
    backbone = mobilenet_v3_small(weights=weights)
    feature_channels = 576

    class FrameEncoder(nn.Module):
        def __init__(self, base):
            super().__init__()
            self.features = base.features
            self.pool = nn.AdaptiveAvgPool2d((1, 1))

        def forward(self, frames):
            fmap = self.features(frames)
            vector = torch.flatten(self.pool(fmap), 1)
            return fmap, vector

    class ConvLSTMCell(nn.Module):
        def __init__(self, input_channels: int, hidden_channels: int):
            super().__init__()
            self.hidden_channels = hidden_channels
            self.gates = nn.Conv2d(input_channels + hidden_channels, 4 * hidden_channels,
                                   kernel_size=3, padding=1)

        def forward(self, x, state):
            h, c = state
            gates = self.gates(torch.cat((x, h), dim=1))
            i, f, g, o = torch.chunk(gates, 4, dim=1)
            i, f, o = torch.sigmoid(i), torch.sigmoid(f), torch.sigmoid(o)
            g = torch.tanh(g)
            c_next = f * c + i * g
            h_next = o * torch.tanh(c_next)
            return h_next, c_next

        def zero_state(self, x):
            b, _, h, w = x.shape
            return (x.new_zeros((b, self.hidden_channels, h, w)),
                    x.new_zeros((b, self.hidden_channels, h, w)))

    class TemporalModel(nn.Module):
        def __init__(self):
            super().__init__()
            self.sequence_length = sequence_length
            self.encoder = FrameEncoder(backbone)
            if architecture == "cnn_gru":
                self.temporal = nn.GRU(feature_channels, 256, batch_first=True)
                self.head = nn.Sequential(nn.LayerNorm(256), nn.Dropout(0.20), nn.Linear(256, num_classes))
            elif architecture == "lrcn_lstm":
                self.temporal = nn.LSTM(feature_channels, 256, batch_first=True)
                self.head = nn.Sequential(nn.LayerNorm(256), nn.Dropout(0.20), nn.Linear(256, num_classes))
            elif architecture == "cnn_transformer":
                self.project = nn.Linear(feature_channels, 256)
                self.position = nn.Parameter(torch.zeros(1, sequence_length, 256))
                layer = nn.TransformerEncoderLayer(d_model=256, nhead=8, dim_feedforward=768,
                                                   dropout=0.15, batch_first=True, norm_first=True,
                                                   activation="gelu")
                self.temporal = nn.TransformerEncoder(layer, num_layers=2,
                                                      norm=nn.LayerNorm(256), enable_nested_tensor=False)
                self.head = nn.Sequential(nn.LayerNorm(256), nn.Dropout(0.20), nn.Linear(256, num_classes))
            elif architecture == "convlstm":
                self.spatial_project = nn.Sequential(nn.Conv2d(feature_channels, 128, 1), nn.BatchNorm2d(128), nn.ReLU(inplace=True))
                self.temporal = ConvLSTMCell(128, 128)
                self.head = nn.Sequential(nn.LayerNorm(128), nn.Dropout(0.20), nn.Linear(128, num_classes))
            elif architecture == "cnn3d_gru":
                self.temporal_conv = nn.Sequential(
                    nn.Conv3d(feature_channels, 192, kernel_size=(3, 1, 1), padding=(1, 0, 0), bias=False),
                    nn.BatchNorm3d(192), nn.GELU(),
                    nn.Conv3d(192, 128, kernel_size=(3, 1, 1), padding=(1, 0, 0), bias=False),
                    nn.BatchNorm3d(128), nn.GELU(),
                )
                self.temporal = nn.GRU(128, 192, batch_first=True)
                self.head = nn.Sequential(nn.LayerNorm(192), nn.Dropout(0.20), nn.Linear(192, num_classes))

        def forward(self, clips):
            # clips: [B,T,C,H,W]; fold B and T to reuse the CNN efficiently.
            b, t, c, h, w = clips.shape
            flat = clips.reshape(b * t, c, h, w)
            fmap, vectors = self.encoder(flat)
            if architecture in {"cnn_gru", "lrcn_lstm"}:
                seq = vectors.reshape(b, t, -1)
                temporal_out, _ = self.temporal(seq)
                pooled = temporal_out[:, -1, :]
            elif architecture == "cnn_transformer":
                seq = self.project(vectors.reshape(b, t, -1))
                seq = seq + self.position[:, :t, :]
                temporal_out = self.temporal(seq)
                pooled = temporal_out.mean(dim=1)
            elif architecture == "convlstm":
                fmap = self.spatial_project(fmap).reshape(b, t, 128, fmap.shape[-2], fmap.shape[-1])
                state = self.temporal.zero_state(fmap[:, 0])
                for step in range(t):
                    state = self.temporal(fmap[:, step], state)
                pooled = torch.nn.functional.adaptive_avg_pool2d(state[0], (1, 1)).flatten(1)
            else:  # 3D CNN + GRU
                fmap = fmap.reshape(b, t, feature_channels, fmap.shape[-2], fmap.shape[-1])
                video_features = fmap.permute(0, 2, 1, 3, 4)
                x3d = self.temporal_conv(video_features)
                seq = x3d.mean(dim=(-1, -2)).transpose(1, 2)
                temporal_out, _ = self.temporal(seq)
                pooled = temporal_out[:, -1, :]
            return self.head(pooled)

    return TemporalModel()


def configure_finetuning(model, *, train_last_blocks: int = 3) -> list[str]:
    """Freeze early pretrained CNN layers, fine-tune tail + temporal head."""
    for param in model.encoder.features.parameters():
        param.requires_grad = False
    children = list(model.encoder.features.children())
    for block in children[-max(1, min(int(train_last_blocks), len(children))):]:
        for param in block.parameters():
            param.requires_grad = True
    for name, param in model.named_parameters():
        if name.startswith("encoder.features."):
            continue
        param.requires_grad = True
    return [name for name, param in model.named_parameters() if param.requires_grad]



def build_pose_lstm(num_landmarks: int = 17, coordinates_per_landmark: int = 3,
                    hidden_size: int = 128, num_classes: int = 2):
    """Optional pose-sequence head; input [B,T,K,C] normalized pose landmarks.

    This branch is for human-action side analysis only. It is not used to grade
    aerial coverage because people are intentionally low-priority in this platform.
    A pose extractor and labelled pose sequences are required before activation.
    """
    import torch
    from torch import nn

    class PoseLSTM(nn.Module):
        def __init__(self):
            super().__init__()
            self.input_features = int(num_landmarks) * int(coordinates_per_landmark)
            self.lstm = nn.LSTM(self.input_features, hidden_size, num_layers=2,
                                batch_first=True, dropout=0.15)
            self.head = nn.Sequential(nn.LayerNorm(hidden_size), nn.Dropout(0.2),
                                      nn.Linear(hidden_size, num_classes))

        def forward(self, landmarks):
            if landmarks.ndim != 4:
                raise ValueError("Pose input harus berbentuk [B,T,K,C].")
            batch, steps, points, coords = landmarks.shape
            if points * coords != self.input_features:
                raise ValueError(f"Pose feature mismatch: expected {self.input_features}, got {points * coords}.")
            seq = landmarks.reshape(batch, steps, self.input_features)
            output, _ = self.lstm(seq)
            return self.head(output[:, -1])

    return PoseLSTM()


def build_motion_lstm_autoencoder(feature_size: int = 8, hidden_size: int = 64,
                                  latent_size: int = 32):
    """Optional unsupervised temporal anomaly model for motion descriptors.

    Input is [B,T,F] descriptors (optical-flow, stability, scale trend, blur, etc.).
    Train on clean/approved flights only; high reconstruction error flags an unusual
    motion pattern for review, not an automatic rejection on its own.
    """
    from torch import nn

    class MotionLSTMAutoencoder(nn.Module):
        def __init__(self):
            super().__init__()
            self.encoder = nn.LSTM(feature_size, hidden_size, batch_first=True)
            self.to_latent = nn.Linear(hidden_size, latent_size)
            self.from_latent = nn.Linear(latent_size, hidden_size)
            self.decoder = nn.LSTM(latent_size, hidden_size, batch_first=True)
            self.output = nn.Linear(hidden_size, feature_size)

        def forward(self, features):
            if features.ndim != 3 or features.shape[-1] != feature_size:
                raise ValueError(f"Motion input harus [B,T,{feature_size}].")
            encoded, _ = self.encoder(features)
            latent = self.to_latent(encoded[:, -1])
            repeated = latent.unsqueeze(1).expand(-1, features.shape[1], -1)
            initial = self.from_latent(latent).unsqueeze(0)
            decoded, _ = self.decoder(repeated, (initial, initial.new_zeros(initial.shape)))
            return self.output(decoded)

    return MotionLSTMAutoencoder()
