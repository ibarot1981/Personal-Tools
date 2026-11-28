function updateScanSummary(summary) {
  const text = document.getElementById('scan-summary-text');
  if (text && typeof summary === 'string') {
    text.value = summary;
    document.getElementById('scan-summary-copy-status').textContent = '';
  }
}

document.getElementById('copy-scan-summary')?.addEventListener('click', async () => {
  const text = document.getElementById('scan-summary-text');
  const status = document.getElementById('scan-summary-copy-status');
  try {
    await navigator.clipboard.writeText(text.value);
    status.textContent = 'Summary copied.';
  } catch {
    text.focus();
    text.select();
    status.textContent = 'Press Ctrl+C (or ⌘C) to copy the selected summary.';
  }
});
