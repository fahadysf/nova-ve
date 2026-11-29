import '@testing-library/jest-dom';

// jsdom does not implement the <dialog> API (showModal/close). The console
// snippet components (#429) use modal dialogs like RecordingsPanel, so the
// unit tests need the minimum surface they rely on: the `open` attribute,
// `dialog.open`, and the close event.
if (typeof HTMLDialogElement !== 'undefined' && !HTMLDialogElement.prototype.showModal) {
  HTMLDialogElement.prototype.show = function (this: HTMLDialogElement) {
    this.setAttribute('open', '');
  };
  HTMLDialogElement.prototype.showModal = function (this: HTMLDialogElement) {
    this.setAttribute('open', '');
  };
  HTMLDialogElement.prototype.close = function (this: HTMLDialogElement) {
    if (!this.hasAttribute('open')) return;
    this.removeAttribute('open');
    this.dispatchEvent(new this.ownerDocument.defaultView!.Event('close'));
  };
}
