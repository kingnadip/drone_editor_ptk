import type { RefObject } from "react";

export interface AccessibleDialogOptions {
  canClose?: boolean;
}

export function useAccessibleDialog(
  open: boolean,
  onClose?: (() => void) | undefined,
  options?: AccessibleDialogOptions,
): { dialogRef: RefObject<HTMLElement> };
