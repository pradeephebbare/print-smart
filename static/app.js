(() => {
  const $ = (selector) => document.querySelector(selector);
  const message = (text, error = false) => {
    const box = $('#message');
    if (!box) return;
    box.textContent = text;
    box.className = `message show${error ? ' error' : ''}`;
  };
  const kiosk = document.body.classList.contains('kiosk-page');
  if (kiosk) {
    const status = $('#job-status');
    const printer = $('#printer-status');
    const pickupInput = $('#pickup-code');
    const pickupButton = $('#pickup-button');
    const pickupStatus = $('#pickup-status');
    let demoPrinter = false;
    let demoSubmitting = false;
    let pickupFeedback = '';
    let lastPhase = null;
    let completionTimer = null;
    const poll = async () => {
      try {
        const res = await fetch('/api/kiosk-status', { cache: 'no-store' });
        const data = await res.json();
        if (lastPhase !== null && data.phase !== lastPhase) pickupFeedback = '';
        lastPhase = data.phase;
        if (data.phase === 'awaiting_code' || data.phase === 'printing') {
          document.body.classList.remove('print-complete');
          $('#print-completion').hidden = true;
          if (completionTimer) window.clearTimeout(completionTimer);
        }
        if (status) status.textContent = data.message || 'Ready for a new print';
        demoPrinter = Boolean(data.demo_printer);
        if (printer) printer.textContent = data.demo_printer
          ? 'Demo printer · animations only'
          : (data.has_printer ? 'Printer ready' : 'Add a printer to this laptop to continue');
        if (!demoSubmitting) document.body.classList.toggle('printing', data.demo_printer && data.phase === 'printing');
        const demoStatus = $('#demo-printer-status');
        if (demoStatus) demoStatus.textContent = data.phase === 'printing' || demoSubmitting
          ? 'Animating print · no paper output'
          : 'Ready · simulation only';
        const awaitingCode = data.phase === 'awaiting_code';
        if (pickupInput) pickupInput.disabled = !awaitingCode;
        if (pickupButton) pickupButton.disabled = !awaitingCode;
        if (pickupStatus) pickupStatus.textContent = pickupFeedback || (
          awaitingCode
            ? 'Enter the one-time code shown on the phone to release its job.'
            : (data.phase === 'printing' && demoPrinter
              ? 'Animating print · no paper output'
              : (data.message || 'A print code will be requested after document setup.'))
        );
        const qr = $('#kiosk-qr');
        const url = $('#session-url');
        if (data.token) {
          if (qr && !qr.src.includes(`/qr/${data.token}.svg`)) qr.src = `/qr/${data.token}.svg`;
          if (url) url.textContent = `${window.location.protocol}//${window.location.host}/u/${data.token}`;
          const code = $('#session-code');
          if (code) code.textContent = data.code || '--------';
        }
      } catch (_) {
        if (status) status.textContent = 'Kiosk connection interrupted. Refresh this screen.';
      }
    };
    poll();
    window.setInterval(poll, 2500);
    const pickupForm = $('#pickup-form');
    pickupForm?.addEventListener('submit', async (event) => {
      event.preventDefault();
      pickupButton.disabled = true;
      pickupFeedback = '';
      pickupStatus.textContent = 'Checking code and sending job…';
      demoSubmitting = demoPrinter;
      if (demoSubmitting) document.body.classList.add('printing');
      try {
        const responsePromise = fetch('/api/kiosk-print', {
          method: 'POST', cache: 'no-store', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ code: pickupInput.value }),
        });
        const response = await responsePromise;
        const result = await response.json();
        if (!response.ok) throw new Error(result.error || 'Could not release this job.');
        pickupInput.value = '';
        pickupFeedback = result.message;
        pickupStatus.textContent = result.message;
        $('#completion-title').textContent = result.simulated ? 'Demo complete' : 'Print complete';
        $('#completion-message').textContent = result.simulated
          ? 'Animation finished · no physical pages were printed.'
          : 'Your pages are ready to collect.';
        $('#print-completion').hidden = false;
        document.body.classList.add('print-complete');
        if (completionTimer) window.clearTimeout(completionTimer);
        completionTimer = window.setTimeout(() => {
          document.body.classList.remove('print-complete');
          $('#print-completion').hidden = true;
        }, 6000);
      } catch (error) {
        pickupFeedback = error.message;
        pickupStatus.textContent = error.message;
      } finally {
        demoSubmitting = false;
        poll();
      }
    });
    return;
  }

  const form = $('#upload-form');
  const joinForm = $('#join-form');
  if (joinForm) {
    joinForm.addEventListener('submit', async (event) => {
      event.preventDefault();
      const button = joinForm.querySelector('button');
      button.disabled = true;
      try {
        const response = await fetch('/api/session-code', {
          method: 'POST', cache: 'no-store', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ code: $('#session-code').value }),
        });
        const result = await response.json();
        if (!response.ok) throw new Error(result.error || 'Could not join this session.');
        window.location.assign(result.url);
      } catch (error) {
        message(error.message, true);
        button.disabled = false;
      }
    });
    return;
  }
  if (!form) return;
  const token = form.elements.token.value;
  const fileInput = $('#document');
  const maxUploadBytes = Number(fileInput.dataset.maxBytes);
  const preview = $('#pdf-preview');
  let uploaded = false;
  let detectedPages = 0;
  let settingsQueue = Promise.resolve();
  const settings = $('#settings');
  const hasPagePicker = Boolean($('#page-count') && $('#range-fields') && $('#specific-fields'));

  const selectedMode = () => document.querySelector('input[name="page-mode"]:checked')?.value || 'all';
  const syncPagePicker = () => {
    if (!hasPagePicker) return;
    const mode = selectedMode();
    $('#range-fields').hidden = mode !== 'range';
    $('#specific-fields').hidden = mode !== 'specific';
    document.querySelectorAll('.mode-card').forEach((card) => {
      card.classList.toggle('is-selected', card.querySelector('input').checked);
    });
    $('#page-range').value = mode === 'range'
      ? $('#range-pages').value.trim()
      : (mode === 'specific' ? $('#specific-pages').value.trim() : '');
  };

  const request = async (action, body, isForm = false) => {
    const options = { method: 'POST', cache: 'no-store', body };
    if (!isForm) options.headers = { 'Content-Type': 'application/json' };
    const response = await fetch(`/api/${token}/${action}`, options);
    const payload = await response.json();
    if (!response.ok) {
      const error = new Error(payload.error || 'The request could not be completed.');
      error.status = response.status;
      throw error;
    }
    return payload;
  };

  const renderSettings = (capabilities) => {
    const media = $('#media');
    media.replaceChildren(...capabilities.media.map((name) => {
      const option = document.createElement('option'); option.value = name; option.textContent = name; return option;
    }));
    $('#duplex-wrap').hidden = !capabilities.duplex;
    $('#duplex').checked = false;
    $('#color').disabled = !capabilities.color;
    if (!capabilities.color) $('#color').value = 'monochrome';
  };

  const updateSettings = () => {
    if (!uploaded) return Promise.resolve();
    syncPagePicker();
    const mode = selectedMode();
    const expression = $('#page-range').value;
    if (hasPagePicker && mode === 'range' && !/^[1-9]\d*(?:\s*-\s*[1-9]\d*)?$/.test(expression)) {
      $('#page-count').textContent = 'Enter one valid page or range';
      return Promise.reject(new Error('Enter a page range such as 2-5, or choose All pages.'));
    }
    if (hasPagePicker && mode === 'specific' && !/^[1-9]\d*(?:\s*,\s*[1-9]\d*)*$/.test(expression)) {
      $('#page-count').textContent = 'Enter individual page numbers';
      return Promise.reject(new Error('Enter individual pages separated by commas, such as 1, 4, 7.'));
    }
    const data = {
      media: $('#media').value,
      page_range: $('#page-range').value,
      copies: $('#copies').value,
      color: $('#color').value,
      duplex: $('#duplex').checked,
    };
    settingsQueue = settingsQueue.catch(() => {}).then(() => request('settings', JSON.stringify(data))).then((result) => {
      $('#price').textContent = '₹0';
      $('#price-detail').textContent = `${result.pages} page${result.pages === 1 ? '' : 's'} · ${result.copies} cop${result.copies === 1 ? 'y' : 'ies'} · free confirmation, no payment configured`;
      if (hasPagePicker) $('#page-count').textContent = `${result.pages} of ${detectedPages} page${detectedPages === 1 ? '' : 's'} selected`;
    });
    return settingsQueue;
  };

  const revokePreview = () => {
    preview.removeAttribute('src');
    $('#preview-wrap').hidden = true;
  };

  fileInput.addEventListener('change', () => {
    revokePreview();
    uploaded = false;
    settings.hidden = true;
    if (!fileInput.files.length) return;
    const file = fileInput.files[0];
    if (file.size > maxUploadBytes) {
      message(`This file is larger than ${Math.round(maxUploadBytes / 1024 / 1024)} MB. Choose a smaller PDF.`, true);
      fileInput.value = '';
      return;
    }
    $('#file-label').textContent = file.name;
    $('#file-summary').textContent = `${file.name} · ${Math.max(1, Math.round(file.size / 1024))} KB`;
    $('#preview-wrap').hidden = true;
    message('Uploading and preparing a preview for this kiosk…');
    const multipart = new FormData(); multipart.append('document', file, file.name);
    request('upload', multipart, true).then((result) => {
      uploaded = true;
      detectedPages = result.pages;
      fileInput.disabled = true;
      renderSettings(result);
      if (hasPagePicker) {
        $('#page-count').textContent = `${detectedPages} page${detectedPages === 1 ? '' : 's'} detected`;
        $('#page-count-label').textContent = `${detectedPages} page${detectedPages === 1 ? '' : 's'} · preview of page 1`;
        $('#range-pages').max = detectedPages;
        $('#specific-pages').max = detectedPages;
      }
      syncPagePicker();
      preview.src = `/api/${token}/preview`;
      $('#preview-wrap').hidden = false;
      settings.hidden = false;
      message(`${result.pages} page${result.pages === 1 ? '' : 's'} detected. Choose all pages, a range, or individual pages.${result.demo_printer ? ' Demo mode: no physical pages will be printed.' : ''}`);
      return updateSettings();
    }).catch((error) => message(error.message, true));
  });

  $('#remove-file').addEventListener('click', async () => {
    try {
      const hadUpload = uploaded;
      if (hadUpload) await request('cancel', JSON.stringify({}));
      fileInput.value = ''; uploaded = false; settings.hidden = true; revokePreview();
      fileInput.disabled = hadUpload;
      message(hadUpload ? 'The document was removed. Scan the new kiosk code to start another session.' : 'The local preview was cleared. Choose a PDF when you are ready.');
    } catch (error) { message(error.message, true); }
  });

  for (const field of [$('#media'), $('#copies'), $('#color'), $('#duplex')]) {
    field.addEventListener('change', () => updateSettings().catch((error) => message(error.message, true)));
  }
  document.querySelectorAll('input[name="page-mode"]').forEach((field) => {
    field.addEventListener('change', () => {
      syncPagePicker();
      updateSettings().catch((error) => message(error.message, true));
    });
  });
  if (hasPagePicker) {
    for (const field of [$('#range-pages'), $('#specific-pages')]) {
      field.addEventListener('change', () => {
        syncPagePicker();
        updateSettings().catch((error) => message(error.message, true));
      });
    }
  } else {
    $('#page-range')?.addEventListener('change', () => {
      updateSettings().catch((error) => message(error.message, true));
    });
  }

  const checkout = async () => {
    const button = $('#print-button');
    button.disabled = true;
    button.textContent = 'Preparing kiosk code…';
    settings.querySelectorAll('input:not([name="page-mode"]),select,button').forEach((field) => { field.disabled = true; });
    try {
      await updateSettings();
      const result = await request('checkout', JSON.stringify({ confirm: true }));
      $('#pickup-code-display').textContent = result.code;
      $('#pickup-code-result').hidden = false;
      button.textContent = 'Code issued';
      message(`${result.message} Your one-time kiosk code is ${result.code}. Enter it on the kiosk screen.`);
    } catch (error) {
      message(error.message, true);
      button.disabled = false;
      button.textContent = 'Get my kiosk code';
      settings.querySelectorAll('input,select,button').forEach((field) => { field.disabled = false; });
    }
  };
  $('#print-button').addEventListener('click', (event) => { event.preventDefault(); checkout(); });
  form.addEventListener('submit', (event) => { event.preventDefault(); checkout(); });

})();
