import type { WsMessage } from "../types";
import { API_BASE } from "./api";

export type SocketState = "connecting" | "open" | "closed";

function wsUrl(batchId: string): string {
  const path = `/api/downloader/batches/${encodeURIComponent(batchId)}/ws`;
  if (API_BASE) return API_BASE.replace(/^http/, "ws") + path;
  const proto = window.location.protocol === "https:" ? "wss" : "ws";
  return `${proto}://${window.location.host}${path}`;
}

/** Persistent batch monitor: reconnects after tab/sleep/network suspension and
 * rejects half-open sockets that remain OPEN without a server pong. */
export class BatchSocket {
  private ws: WebSocket | null = null;
  private closedByUser = false;
  private retry = 0;
  private pingTimer: number | null = null;
  private staleTimer: number | null = null;
  private reconnectTimer: number | null = null;
  private lastPongAt = 0;
  private connectingSince = 0;
  private connectTimer: number | null = null;

  constructor(
    private batchId: string,
    private onMessage: (msg: WsMessage) => void,
    private onState: (state: SocketState) => void,
  ) {
    document.addEventListener("visibilitychange", this.onForeground);
    window.addEventListener("focus", this.onForeground);
    window.addEventListener("pageshow", this.onForeground);
    window.addEventListener("online", this.onForeground);
    this.connect();
  }

  private clearHeartbeat() {
    if (this.connectTimer !== null) window.clearTimeout(this.connectTimer);
    this.connectTimer = null;
    if (this.pingTimer !== null) window.clearInterval(this.pingTimer);
    if (this.staleTimer !== null) window.clearInterval(this.staleTimer);
    this.pingTimer = null;
    this.staleTimer = null;
  }

  private onForeground = () => {
    if (this.closedByUser) return;
    if (this.reconnectTimer !== null) {
      window.clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    const ws = this.ws;
    if (ws?.readyState === WebSocket.OPEN) {
      if (Date.now() - this.lastPongAt > 45000) {
        ws.close();
        return;
      }
      try { ws.send("ping"); ws.send("snapshot"); }
      catch { ws.close(); }
    } else if (ws?.readyState === WebSocket.CONNECTING) {
      // Keep one connection attempt, but abandon it if the browser/network left it stuck.
      if (Date.now() - this.connectingSince > 20000) ws.close();
      return;
    } else {
      this.connect();
    }
  };

  private connect() {
    if (this.closedByUser) {
      this.onState("closed");
      return;
    }
    this.onState("connecting");
    let ws: WebSocket;
    try { ws = new WebSocket(wsUrl(this.batchId)); }
    catch {
      this.onState("closed");
      this.scheduleReconnect();
      return;
    }
    this.ws = ws;
    this.connectingSince = Date.now();
    this.connectTimer = window.setTimeout(() => {
      if (this.ws === ws && ws.readyState === WebSocket.CONNECTING) ws.close();
    }, 20000);
    ws.onopen = () => {
      if (this.ws !== ws || this.closedByUser) { ws.close(); return; }
      this.connectingSince = 0;
      this.retry = 0;
      this.lastPongAt = Date.now();
      this.onState("open");
      this.clearHeartbeat();
      this.pingTimer = window.setInterval(() => {
        if (ws.readyState === WebSocket.OPEN) {
          try { ws.send("ping"); } catch { ws.close(); }
        }
      }, 15000);
      this.staleTimer = window.setInterval(() => {
        if (ws.readyState === WebSocket.OPEN && Date.now() - this.lastPongAt > 45000) ws.close();
      }, 10000);
      try { ws.send("snapshot"); } catch { ws.close(); }
    };
    ws.onmessage = (ev) => {
      if (this.ws !== ws || this.closedByUser) return;
      try {
        const parsed = JSON.parse(ev.data) as { type?: string };
        if (parsed.type === "pong") {
          this.lastPongAt = Date.now();
          return;
        }
        this.onMessage(parsed as WsMessage);
      } catch { /* Ignore malformed status frames. */ }
    };
    ws.onclose = () => {
      if (this.ws !== ws) return;
      this.ws = null;
      this.connectingSince = 0;
      this.clearHeartbeat();
      this.onState("closed");
      this.scheduleReconnect();
    };
    ws.onerror = () => ws.close();
  }

  private scheduleReconnect() {
    if (this.closedByUser || this.reconnectTimer !== null) return;
    const delay = Math.min(10000, 1000 * 2 ** this.retry++);
    this.reconnectTimer = window.setTimeout(() => {
      this.reconnectTimer = null;
      if (!this.closedByUser) this.connect();
    }, delay);
  }

  requestSnapshot() {
    if (this.ws?.readyState === WebSocket.OPEN) {
      try { this.ws.send("snapshot"); } catch { this.ws.close(); }
    }
  }

  close() {
    this.closedByUser = true;
    if (this.reconnectTimer !== null) window.clearTimeout(this.reconnectTimer);
    this.reconnectTimer = null;
    this.clearHeartbeat();
    document.removeEventListener("visibilitychange", this.onForeground);
    window.removeEventListener("focus", this.onForeground);
    window.removeEventListener("pageshow", this.onForeground);
    window.removeEventListener("online", this.onForeground);
    this.ws?.close();
    this.ws = null;
  }
}
