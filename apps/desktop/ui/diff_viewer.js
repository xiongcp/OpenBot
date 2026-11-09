export function buildDiffModel(diffLines = [], mode = 'split', { oldSha256 = null, newSha256 = null } = {}) {
  if (!['split', 'unified'].includes(mode)) throw Error('INVALID_DIFF_MODE');
  const rows = [];
  let oldLine = 1;
  let newLine = 1;
  for (const raw of diffLines) {
    const text = String(raw ?? '');
    if (text.startsWith('---') || text.startsWith('+++') || text.startsWith('@@')) {
      rows.push({ kind: 'meta', oldLine: null, newLine: null, leftText: text, rightText: text, text });
    } else if (text.startsWith('-')) {
      rows.push({ kind: 'remove', oldLine: oldLine++, newLine: null, leftText: text.slice(1), rightText: '', text });
    } else if (text.startsWith('+')) {
      rows.push({ kind: 'add', oldLine: null, newLine: newLine++, leftText: '', rightText: text.slice(1), text });
    } else {
      const clean = text.startsWith(' ') ? text.slice(1) : text;
      rows.push({ kind: 'context', oldLine: oldLine++, newLine: newLine++, leftText: clean, rightText: clean, text: clean });
    }
  }
  return {
    mode,
    oldBadge: oldSha256 ? String(oldSha256).slice(0, 8) : 'none',
    newBadge: newSha256 ? String(newSha256).slice(0, 8) : 'none',
    rows,
  };
}

export function computeApprovalCountdown(
  expiresAtMs,
  nowMs,
  {
    preconditionDrift = false,
    truncated = false,
    approvable = true,
    dataClass = 'WORKSPACE',
    unapprovableReason = null,
  } = {}
) {
  const remainingMs = Math.max(0, Number(expiresAtMs) - Number(nowMs));
  const remainingSeconds = Math.ceil(remainingMs / 1000);
  const expired = remainingMs <= 0;
  const unapprovable =
    approvable === false ||
    Boolean(truncated) ||
    Boolean(preconditionDrift) ||
    dataClass === 'SECRET';
  const approveDisabled = expired || unapprovable;
  const reason = expired
    ? 'EXPIRED'
    : unapprovableReason ||
      (truncated
        ? 'DIFF_TRUNCATED'
        : preconditionDrift
          ? 'PRECONDITION_DRIFT'
          : dataClass === 'SECRET'
            ? 'SECRET_DATA_CLASS'
            : !approvable
              ? 'UNAPPROVABLE'
              : null);
  return {
    remainingMs,
    remainingSeconds,
    expired,
    preconditionDrift: Boolean(preconditionDrift),
    truncated: Boolean(truncated),
    approveDisabled,
    regenerateRequired: approveDisabled,
    reason,
  };
}

export function buildMultiFileDiffModel(preview = {}, mode = 'split') {
  const rawFiles =
    Array.isArray(preview.files) && preview.files.length
      ? preview.files
      : [
          {
            path: preview.target_path || 'target',
            old_sha256: preview.old_sha256 || null,
            new_sha256: preview.new_sha256 || null,
            diff_lines: Array.isArray(preview.diff_lines) ? preview.diff_lines : [],
            truncated: Boolean(preview.truncated),
            binary: false,
            precondition_drift: Boolean(preview.precondition_drift),
          },
        ];
  const files = rawFiles.map((f) => ({
    path: String(f.path || 'target'),
    oldSha256: f.old_sha256 || null,
    newSha256: f.new_sha256 || null,
    truncated: Boolean(f.truncated),
    binary: Boolean(f.binary),
    preconditionDrift: Boolean(f.precondition_drift),
    model: buildDiffModel(f.diff_lines || [], mode, {
      oldSha256: f.old_sha256,
      newSha256: f.new_sha256,
    }),
  }));
  const anyDrift = Boolean(preview.precondition_drift) || files.some((f) => f.preconditionDrift);
  const anyTruncated = Boolean(preview.truncated) || files.some((f) => f.truncated);
  const anyBinary = files.some((f) => f.binary);
  const approvable =
    preview.approvable !== false && !anyDrift && !anyTruncated && !anyBinary && preview.data_class !== 'SECRET';
  return {
    mode,
    fileCount: files.length,
    files,
    anyDrift,
    anyTruncated,
    anyBinary,
    approvable,
    unapprovableReason: preview.unapprovable_reason || (anyBinary ? 'BINARY_FILE' : anyTruncated ? 'DIFF_TRUNCATED' : anyDrift ? 'PRECONDITION_DRIFT' : null),
  };
}
