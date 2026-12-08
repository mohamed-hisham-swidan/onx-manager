export interface OnxDesktopPanelBridge {
  readonly isDesktop: true;
  readonly platform: string;
  readonly switchConnection: () => Promise<void>;
}

declare global {
  interface Window {
    onxDesktop?: OnxDesktopPanelBridge;
  }
}
