import type { ReactElement, ReactNode } from "react";

export interface PlatformShellProps {
  activePlatform?: string;
  title?: string;
  health?: object | null;
  backendOnline?: boolean | null;
  actions?: ReactNode;
  contentMode?: "default" | "full";
  children?: ReactNode;
}

declare const PlatformShell: (props: PlatformShellProps) => ReactElement;
export default PlatformShell;
