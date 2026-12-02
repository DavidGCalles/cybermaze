// wsClient.js
// Small transport layer: connects to simulator and forwards payloads to the renderer API (CyberRenderer).

(function () {
  // Route the WS through the front's nginx proxy (nginx.front.conf: /ws/ -> cybermaze-sim:4000).
  // location.host works from any machine: localhost, LAN IP or a future domain.
  const wsProto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  const WS_URL = `${wsProto}//${location.host}/ws/`;

  let socket = null;
  let reconnectDelay = 1000;
  let rendererStarted = false;

  function connect() {
    socket = new WebSocket(WS_URL);
    socket.addEventListener('open', () => {
      console.log('[WS] connected');
      reconnectDelay = 1000;
      // Init the renderer only once per page load; reconnects reuse the
      // existing PIXI.Application (cybermaze #5: each init used to leak a
      // render loop + an extra WebGL context).
      if (!rendererStarted && window.CyberRenderer && typeof window.CyberRenderer.init === 'function') {
        rendererStarted = true;
        try { window.CyberRenderer.init(); } catch (e) { console.warn('Renderer init failed', e); }
      }
    });

    socket.addEventListener('message', (ev) => {
      try {
        const payload = JSON.parse(ev.data);
        if (payload.type === 'INIT_MAP') {
          if (window.CyberRenderer && typeof window.CyberRenderer.setMap === 'function') {
            window.CyberRenderer.setMap(payload.map);
          }
        } else {
          if (window.CyberRenderer && typeof window.CyberRenderer.applyPayload === 'function') {
            window.CyberRenderer.applyPayload(payload);
          }
        }
      } catch (e) {
        console.error('Invalid payload', e);
      }
    });

    socket.addEventListener('close', () => {
      console.log('[WS] closed, reconnecting in', reconnectDelay);
      setTimeout(connect, reconnectDelay);
      reconnectDelay = Math.min(10000, reconnectDelay * 1.5);
    });

    socket.addEventListener('error', (e) => {
      console.error('[WS] error', e);
      try { socket.close(); } catch (e) {}
    });
  }

  // Start
  connect();
})();
