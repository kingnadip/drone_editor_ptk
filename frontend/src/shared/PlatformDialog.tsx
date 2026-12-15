import type { ReactNode } from "react";
import Modal from "./Modal";

export interface PlatformDialogProps {
  open: boolean;
  title?: ReactNode;
  children?: ReactNode;
  onClose?: () => void;
  onConfirm?: () => void | Promise<void>;
  confirmText?: string;
  cancelText?: string;
  tone?: "primary" | "danger" | string;
  busy?: boolean;
  canClose?: boolean;
  closeOnBackdrop?: boolean;
  wide?: boolean;
  footer?: ReactNode;
}

/** Compact confirm/prompt dialog built on the exact Trimmer modal shell. */
export default function PlatformDialog({
  open, title, children, onClose, onConfirm, confirmText = "Lanjutkan", cancelText = "Batal",
  tone = "primary", busy = false, canClose = true, closeOnBackdrop = true, wide = false, footer,
}: PlatformDialogProps) {
  const dialogCanClose = canClose && !busy;
  const dialogFooter = footer ?? (onConfirm ? (
    <>
      <button type="button" className="modal-action secondary" onClick={onClose} disabled={busy || !dialogCanClose}>{cancelText}</button>
      <button type="button" className={`modal-action ${tone}`} onClick={onConfirm} disabled={busy}>{busy ? "Memproses…" : confirmText}</button>
    </>
  ) : null);
  return (
    <Modal open={open} title={title} onClose={onClose} canClose={dialogCanClose}
      closeOnBackdrop={closeOnBackdrop} wide={wide} footer={dialogFooter}>
      {children}
    </Modal>
  );
}
