import { Channel, invoke } from "@tauri-apps/api/core";
import { listen } from "@tauri-apps/api/event";
import type { Batch, BridgeState, Transport } from "./transport";

export const tauriTransport: Transport = {
  call: (method, params) => invoke("rpc", { method, params }),
  async subscribe(filter, onBatch) {
    const channel = new Channel<Batch>();
    channel.onmessage = onBatch;
    const id = await invoke<number>("subscribe", { params: filter, channel });
    return () => {
      channel.onmessage = () => {};
      void invoke("unsubscribe", { id });
    };
  },
  onState(listener) {
    let live = true;
    // Listen first and ask second: a change in between would be lost the other way round.
    const stop = listen<BridgeState>("bridge", (e) => live && listener(e.payload));
    void stop.then(() => invoke<BridgeState>("bridge_state")).then((state) => live && listener(state));
    return () => {
      live = false;
      void stop.then((off) => off());
    };
  },
  openFolder: (kind, id) => invoke("open_folder", { kind, id }),
  openLink: (url) => invoke("open_link", { url }),
  pickRepo: () => invoke("pick_repo"),
  pickImport: () => invoke("pick_import"),
  saveExport: (kind, id) => invoke("save_export", { kind, id }),
  startService: () => invoke("start_service"),
};
