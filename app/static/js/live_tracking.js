(() => {
  const endpoint = "/pos/heartbeat";
  const csrf = document.querySelector('meta[name="csrf-token"]')?.content;
  if (!csrf) return;

  const send = (coords) => fetch(endpoint, {
    method: "POST",
    credentials: "same-origin",
    headers: { "Content-Type": "application/json", "X-CSRFToken": csrf },
    body: JSON.stringify(coords || {}),
    keepalive: true,
  }).catch(() => {});

  const ping = () => {
    if (!navigator.geolocation) return void send(null);
    navigator.geolocation.getCurrentPosition(
      ({ coords }) => send({ latitude: coords.latitude, longitude: coords.longitude, accuracy: coords.accuracy }),
      () => send(null),
      { enableHighAccuracy: false, maximumAge: 120000, timeout: 8000 },
    );
  };

  ping();
  window.setInterval(ping, 60000);
})();
