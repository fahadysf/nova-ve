/*
 * Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
 * SPDX-License-Identifier: Apache-2.0
 */

(function () {
  /* Terminal font families shipped by nova-ve (deploy/guacamole/fonts,
   * installed into guacd). Offered as suggestions on the client menu's
   * "Font name" field so operators get a dropdown instead of guessing. */
  var NOVA_VE_TERMINAL_FONTS = [
    'Roboto Mono',
    'JetBrainsMono Nerd Font Mono',
    'FiraCode Nerd Font Mono',
    'MesloLGS Nerd Font Mono'
  ];

  function suppressKnownClientNoise() {
    var knownMessage = "Cannot read properties of undefined (reading 'bind')";
    if (window.__novaVeConsolePatched) return;

    var originalConsoleError = window.console.error.bind(window.console);
    window.console.error = function () {
      if (arguments.length && String(arguments[0]).includes(knownMessage)) return;
      return originalConsoleError.apply(window.console, arguments);
    };

    window.addEventListener(
      'error',
      function (event) {
        if (event && typeof event.message === 'string' && event.message.includes(knownMessage)) {
          event.preventDefault();
        }
      },
      true
    );

    window.__novaVeConsolePatched = true;
  }

  function stripDeprecatedViewportKey() {
    var viewportMeta = document.querySelector('meta[name="viewport"]');
    if (!viewportMeta || !viewportMeta.content) return;
    viewportMeta.content = viewportMeta.content.replace(/,?target-densitydpi=[^,]+/, '');
  }

  function patchTunnelService() {
    if (typeof angular === 'undefined') return false;

    var injector = angular.element(document.body).injector();
    if (!injector) return false;

    var $q = injector.get('$q');
    var tunnelService = injector.get('tunnelService');
    if (!tunnelService || tunnelService.__novaVePatched) return !!tunnelService;

    var originalGetSharingProfiles = tunnelService.getSharingProfiles
      ? tunnelService.getSharingProfiles.bind(tunnelService)
      : null;
    if (originalGetSharingProfiles) {
      tunnelService.getSharingProfiles = function (uuid) {
        return originalGetSharingProfiles(uuid).catch(function () {
          return $q.when([]);
        });
      };
    }

    var originalGetProtocol = tunnelService.getProtocol
      ? tunnelService.getProtocol.bind(tunnelService)
      : null;
    if (originalGetProtocol) {
      tunnelService.getProtocol = function (uuid) {
        return originalGetProtocol(uuid).catch(function () {
          return $q.when('');
        });
      };
    }

    tunnelService.__novaVePatched = true;
    return true;
  }

  function installFontNameSuggestions() {
    var datalist = document.getElementById('nova-ve-terminal-fonts');
    if (!datalist) {
      datalist = document.createElement('datalist');
      datalist.id = 'nova-ve-terminal-fonts';
      NOVA_VE_TERMINAL_FONTS.forEach(function (name) {
        var option = document.createElement('option');
        option.value = name;
        datalist.appendChild(option);
      });
      document.body.appendChild(datalist);
    }

    var inputs = document.querySelectorAll('.labeled-field-font-name input[type=text]');
    for (var i = 0; i < inputs.length; i += 1) {
      if (inputs[i].getAttribute('list')) continue;
      inputs[i].setAttribute('list', 'nova-ve-terminal-fonts');
      inputs[i].setAttribute('autocomplete', 'off');
    }
  }

  function startFontSuggestionWatch() {
    // The client menu renders/re-renders after connect; keep attaching
    // the font suggestions as the menu DOM appears. Idempotent guard so
    // the retry loop below can never double-install it.
    if (window.__novaVeFontWatch) return;
    window.__novaVeFontWatch = window.setInterval(installFontNameSuggestions, 2000);
  }

  var NOVA_VE_LAUNCH_URL = null;

  function captureLaunchUrl() {
    try {
      var sources = [window.location.hash || '', window.location.search || ''];
      for (var i = 0; i < sources.length; i += 1) {
        var qIndex = sources[i].indexOf('?');
        if (qIndex === -1) continue;
        var params = new URLSearchParams(sources[i].slice(qIndex + 1));
        var candidate = params.get('novaVeLaunch');
        if (candidate && candidate.indexOf('/api/labs/') === 0 && candidate.indexOf('//') !== 0) {
          NOVA_VE_LAUNCH_URL = candidate;
          return;
        }
      }
    } catch (_err) {
      /* ignore malformed URLs */
    }
  }

  function buildReconnectUrl(launchUrl) {
    try {
      var parsed = new URL(launchUrl, window.location.origin);
      parsed.searchParams.set('ts', String(Date.now()));
      return parsed.pathname + parsed.search;
    } catch (_err) {
      return launchUrl;
    }
  }

  function handleNovaVeReconnect() {
    if (window.parent && window.parent !== window) {
      window.parent.postMessage({ type: 'nova-ve:console-reconnect' }, window.location.origin);
      return;
    }
    if (NOVA_VE_LAUNCH_URL) {
      window.location.assign(buildReconnectUrl(NOVA_VE_LAUNCH_URL));
      return;
    }
    window.location.reload();
  }

  function handleNovaVeClose() {
    if (window.parent && window.parent !== window) {
      window.parent.postMessage({ type: 'nova-ve:console-close' }, window.location.origin);
      return;
    }
    window.close();
  }

  function overrideDisconnectNotifications() {
    var containers = document.querySelectorAll('.notification .buttons');
    for (var i = 0; i < containers.length; i += 1) {
      var buttons = containers[i];
      var hasGuacAction =
        buttons.querySelector('.reconnect.button, .home.button, .logout.button') !== null;
      if (!hasGuacAction) continue;

      var nativeButtons = buttons.querySelectorAll('.reconnect.button, .home.button, .logout.button');
      for (var j = 0; j < nativeButtons.length; j += 1) {
        nativeButtons[j].style.display = 'none';
      }

      if (buttons.getAttribute('data-nova-ve-disconnect-patched') === '1') continue;
      buttons.setAttribute('data-nova-ve-disconnect-patched', '1');

      var reconnectBtn = document.createElement('button');
      reconnectBtn.type = 'button';
      reconnectBtn.className = 'button nova-ve-reconnect';
      reconnectBtn.setAttribute('data-testid', 'nova-ve-guac-reconnect');
      reconnectBtn.textContent = 'Reconnect';
      reconnectBtn.addEventListener('click', function (event) {
        event.preventDefault();
        event.stopPropagation();
        handleNovaVeReconnect();
      });

      var closeBtn = document.createElement('button');
      closeBtn.type = 'button';
      closeBtn.className = 'button nova-ve-close';
      closeBtn.setAttribute('data-testid', 'nova-ve-guac-close');
      closeBtn.textContent = 'Close';
      closeBtn.addEventListener('click', function (event) {
        event.preventDefault();
        event.stopPropagation();
        handleNovaVeClose();
      });

      buttons.appendChild(reconnectBtn);
      buttons.appendChild(closeBtn);
    }
  }

  function startDisconnectObserver() {
    if (window.__novaVeDisconnectObserver || typeof MutationObserver === 'undefined') return;
    if (!document.body) return;
    var observer = new MutationObserver(function () {
      overrideDisconnectNotifications();
    });
    observer.observe(document.body, { childList: true, subtree: true });
    window.__novaVeDisconnectObserver = observer;
  }

  function installPatchLoop() {
    captureLaunchUrl();
    window.addEventListener('hashchange', captureLaunchUrl);
    suppressKnownClientNoise();
    stripDeprecatedViewportKey();
    installFontNameSuggestions();
    startFontSuggestionWatch();
    overrideDisconnectNotifications();
    startDisconnectObserver();

    if (patchTunnelService()) return;

    var attempts = 0;
    var interval = window.setInterval(function () {
      stripDeprecatedViewportKey();
      overrideDisconnectNotifications();
      attempts += 1;
      if (patchTunnelService() || attempts >= 100) {
        window.clearInterval(interval);
      }
    }, 200);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', installPatchLoop, { once: true });
  } else {
    installPatchLoop();
  }
})();
