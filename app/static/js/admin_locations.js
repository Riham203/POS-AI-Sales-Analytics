(() => {
  const root = document.getElementById("locations-page");
  const apiKey = root?.dataset.googleMapsKey;
  const hosts = [...document.querySelectorAll(".place-autocomplete")];
  if (!root || !apiKey || !hosts.length) return;

  const setStatus = (host, message, isError = false) => {
    const status = host.closest("label, .location-place-column")?.querySelector(".place-status")
      || host.parentElement.querySelector(".place-status");
    if (!status) return;
    status.textContent = message;
    status.classList.toggle("is-error", isError);
  };

  const showFailure = (message) => {
    hosts.forEach((host) => setStatus(host, message, true));
    const createButton = document.querySelector("#location-create-form button[type=submit]");
    if (createButton) createButton.disabled = true;
  };

  window.initPhoenixPlaceSearch = async () => {
    try {
      const { PlaceAutocompleteElement } = await google.maps.importLibrary("places");
      hosts.forEach((host) => {
        const form = host.closest("form");
        const widget = new PlaceAutocompleteElement();
        widget.placeholder = host.dataset.placeholder || "Search Google Maps";
        widget.requestedRegion = "in";
        widget.includedRegionCodes = ["in"];
        widget.setAttribute("aria-label", "Search for a business location");
        host.replaceChildren(widget);
        widget.addEventListener("gmp-error", () => {
          setStatus(host, "Google Maps place search was denied. Check API key restrictions, billing, Places API (New), and quota.", true);
          const saveButton = form?.id === "location-create-form" ? form.querySelector("button[type=submit]") : null;
          if (saveButton) saveButton.disabled = true;
        });
        widget.addEventListener("gmp-select", async (event) => {
          setStatus(host, "Resolving selected place…");
          const button = form?.querySelector("button[type=submit]");
          if (button) button.disabled = true;
          try {
            const place = event.placePrediction.toPlace();
            await place.fetchFields({ fields: ["displayName", "formattedAddress", "location", "id"] });
            const latitude = typeof place.location?.lat === "function" ? place.location.lat() : place.location?.lat;
            const longitude = typeof place.location?.lng === "function" ? place.location.lng() : place.location?.lng;
            const name = place.formattedAddress || place.displayName;
            if (!name || !Number.isFinite(latitude) || !Number.isFinite(longitude)) {
              throw new Error("Google Maps did not return a name and coordinates for this result.");
            }
            form.querySelector('[name="place_name"]').value = name;
            form.querySelector('[name="latitude"]').value = latitude;
            form.querySelector('[name="longitude"]').value = longitude;
            form.querySelector('[name="place_id"]').value = place.id || "";
            const pill = form.querySelector(".coordinate-pill");
            if (pill) pill.textContent = `${latitude.toFixed(5)}, ${longitude.toFixed(5)}`;
            const currentName = form.querySelector(".location-current-name");
            if (currentName) currentName.textContent = name;
            setStatus(host, "Place verified with Google Maps.");
            if (button) button.disabled = false;
          } catch (error) {
            setStatus(host, `${error.message || "Google Maps could not resolve this place."} Check API key access, billing, Places API (New), and quota.`, true);
            if (button && form.id !== "location-create-form") button.disabled = false;
          }
        });
      });
    } catch (_error) {
      showFailure("Google Maps Places could not load. Check the API key, billing, Places API (New), and quota.");
    }
  };

  const script = document.createElement("script");
  script.async = true;
  script.src = `https://maps.googleapis.com/maps/api/js?key=${encodeURIComponent(apiKey)}&loading=async&libraries=places&callback=initPhoenixPlaceSearch`;
  script.onerror = () => showFailure("Google Maps Places could not load. Check the API key, billing, Places API (New), and quota.");
  document.head.appendChild(script);
})();
