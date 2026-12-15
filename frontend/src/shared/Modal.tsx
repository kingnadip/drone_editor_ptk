import { useId, type PointerEvent, type ReactNode } from "react";
import { useAccessibleDialog } from "./useAccessibleDialog";

type ModalRole = "dialog" | "alertdialog";

export interface ModalProps {
  open: boolean;
  title?: ReactNode;
  onClose?: () => void;
  children?: ReactNode;
  footer?: ReactNode;
  wide?: boolean;
  className?: string;
  bodyClassName?: string;
  closeOnBackdrop?: boolean;
  canClose?: boolean;
  showCloseButton?: boolean;
  closeLabel?: string;
  role?: ModalRole;
}

/**
 * One canonical modal shell for the entire application.
 * DOM structure and class names are intentionally identical to Trimmer.
 */
export default function Modal({
  open,
  title,
  onClose,
  children,
  footer,
  wide = false,
  className = "",
  bodyClassName = "",
  closeOnBackdrop = true,
  canClose = true,
  showCloseButton = true,
  closeLabel = "Tutup",
  role = "dialog",
}: ModalProps) {
  const titleId = useId();
  const dialogCanClose = Boolean(canClose && onClose);
  const { dialogRef } = useAccessibleDialog(open, onClose, { canClose: dialogCanClose });
  if (!open) return null;

  const onBackdropPointerDown = (event: PointerEvent<HTMLDivElement>) => {
    if (closeOnBackdrop && dialogCanClose && event.target === event.currentTarget) onClose?.();
  };

  return (
    <div className="modal-backdrop" data-dvp-dialog-backdrop onPointerDown={onBackdropPointerDown}>
      <section
        ref={dialogRef}
        className={`modal${wide ? " modal-wide" : ""}${className ? ` ${className}` : ""}`}
        role={role}
        aria-modal="true"
        aria-labelledby={titleId}
        tabIndex={-1}
      >
        <header className="modal-head">
          <h3 id={titleId}>{title}</h3>
          {showCloseButton && (
            <button
              type="button"
              className="btn-icon"
              onClick={() => dialogCanClose && onClose?.()}
              disabled={!dialogCanClose}
              aria-label={closeLabel}
              title={closeLabel}
            >×</button>
          )}
        </header>
        <div className={`modal-body${bodyClassName ? ` ${bodyClassName}` : ""}`}>{children}</div>
        {footer != null && <footer className="modal-foot">{footer}</footer>}
      </section>
    </div>
  );
}
