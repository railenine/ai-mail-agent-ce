(() => {
    // Following a crafted link to the viewer must never request an image.
    if (window.parent === window) return;

    const done = (ok, width, height) => window.parent.postMessage(
        { type: "mail-image-settled", ok, width, height }, window.location.origin
    );

    let url;
    try {
        const value = decodeURIComponent(window.location.hash.slice(1));
        const authority = /^https:\/\/([^/?#]+)/i.exec(value)?.[1];
        if (!authority || /[@%]/.test(authority) || /[\\\u0000-\u0020\u007f]/.test(value)) {
            return done(false);
        }
        url = new URL(value);
        // Keep in sync with _media_url in src/mail/html_preview.py. Validate the
        // browser's canonical hostname, including its IP address normalization.
        const host = url.hostname.replace(/\.+$/, "");
        const publicHost = /^(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+(?:[a-z]{2,63}|xn--[a-z0-9-]{2,59})$/;
        if (url.protocol !== "https:" || url.port || url.username || url.password ||
            url.origin === window.location.origin || !publicHost.test(host) ||
            /\.(?:localhost|local|lan|internal)$/.test(host)) {
            return done(false);
        }
    } catch {
        return done(false);
    }

    // The response CSP allows HTTPS images; intersect it with this exact
    // origin so a redirect cannot change the validated destination.
    const policy = document.createElement("meta");
    policy.httpEquiv = "Content-Security-Policy";
    policy.content = `img-src ${url.origin}`;
    document.head.append(policy);

    const image = document.createElement("img");
    image.alt = "";
    image.referrerPolicy = "no-referrer";
    Object.assign(document.body.style, { margin: "0", height: "100vh" });
    Object.assign(image.style, { display: "block", width: "100%", height: "100%", objectFit: "contain" });
    image.addEventListener("load", () => done(true, image.naturalWidth, image.naturalHeight), { once: true });
    image.addEventListener("error", () => done(false), { once: true });
    document.body.append(image);
    image.src = url.href;
})();
