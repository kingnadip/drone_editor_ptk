"""Generated/used by local Drone Video Platform YOLOX-S fine-tuning runner."""
import os
from yolox.exp import Exp as MyExp
from yolox.data import COCODataset, TrainTransform, ValTransform


class Exp(MyExp):
    def __init__(self):
        super().__init__()
        self.num_classes = int(os.environ.get("DVP_NUM_CLASSES", "1"))
        # Match official YOLOX-S backbone/head dimensions so the public S checkpoint
        # can be loaded for transfer learning (depth=0.33, width=0.50).
        self.depth = 0.33
        self.width = 0.50
        self.data_dir = os.environ["DVP_COCO_DATASET"]
        self.train_name = "train2017"
        self.val_name = os.environ.get("DVP_EVAL_SPLIT", "val2017")
        self.max_epoch = int(os.environ.get("DVP_EPOCHS", "30"))
        self.data_num_workers = int(os.environ.get("DVP_WORKERS", "2"))
        self.input_size = (640, 640)
        self.test_size = (640, 640)
        self.eval_interval = 1
        self.print_interval = 20
        self.exp_name = "dvp_yolox_s"
        self.warmup_epochs = min(3, max(1, self.max_epoch // 10))
        self.no_aug_epochs = min(5, max(1, self.max_epoch // 5))
        self.enable_mixup = False
        self.mosaic_scale = (0.8, 1.4)
        self.degrees = 5.0
        self.translate = 0.08
        self.scale = (0.5, 1.5)
        self.shear = 1.0

    def get_dataset(self, cache=False, cache_type="ram"):
        return COCODataset(
            data_dir=self.data_dir,
            json_file="instances_train2017.json",
            name="train2017",
            img_size=self.input_size,
            preproc=TrainTransform(max_labels=50, flip_prob=self.flip_prob, hsv_prob=self.hsv_prob),
            cache=cache,
            cache_type=cache_type,
        )

    def get_eval_dataset(self, **kwargs):
        return COCODataset(
            data_dir=self.data_dir,
            json_file=f"instances_{self.val_name}.json",
            name=self.val_name,
            img_size=self.test_size,
            preproc=ValTransform(legacy=False),
        )
