import { useEffect, useRef } from "react";

const FOCUSABLE = [
  "button:not(:disabled)", "a[href]", "input:not(:disabled)", "select:not(:disabled)",
  "textarea:not(:disabled)", "[tabindex]:not([tabindex='-1'])",
].join(",");

/** Shared keyboard/focus behavior for modal dialogs across DVP modules. */
export function useAccessibleDialog(open, onClose, options = {}) {
  const dialogRef = useRef(null);
  const closeRef = useRef(onClose);
  const canClose = options.canClose !== false;

  useEffect(() => { closeRef.current = onClose; }, [onClose]);

  useEffect(() => {
    if (!open) return undefined;
    const previouslyFocused = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const focusFirst = () => {
      const dialog = dialogRef.current;
      if (!dialog) return;
      const candidates = Array.from(dialog.querySelectorAll(FOCUSABLE));
      const first = candidates.find((node) => !node.closest("[hidden], [aria-hidden='true']") && node.getClientRects().length > 0);
      (first || dialog).focus({ preventScroll: true });
    };
    const focusFrame = window.requestAnimationFrame(focusFirst);
    const onKeyDown = (event) => {
      if (event.key === "Escape" && canClose) {
        event.preventDefault();
        event.stopPropagation();
        closeRef.current?.();
        return;
      }
      if (event.key !== "Tab" || !dialogRef.current) return;
      const dialog = dialogRef.current;
      const focusable = Array.from(dialog.querySelectorAll(FOCUSABLE)).filter(
        (node) => !node.closest("[hidden], [aria-hidden='true']") && node.getClientRects().length > 0,
      );
      if (!focusable.length) { event.preventDefault(); dialog.focus(); return; }
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      if (event.shiftKey && (document.activeElement === first || !dialog.contains(document.activeElement))) {
        event.preventDefault(); last.focus();
      } else if (!event.shiftKey && (document.activeElement === last || !dialog.contains(document.activeElement))) {
        event.preventDefault(); first.focus();
      }
    };
    window.addEventListener("keydown", onKeyDown, true);
    return () => {
      window.cancelAnimationFrame(focusFrame);
      window.removeEventListener("keydown", onKeyDown, true);
      if (previouslyFocused?.isConnected) previouslyFocused.focus({ preventScroll: true });
    };
  }, [open, canClose]);

  return { dialogRef };
}
