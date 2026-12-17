import * as React from "react";

function LinkedSessionNotice({ loading, onContinue }) {
  if (loading) {
    return <p role="status">Checking the linked session…</p>;
  }
  return (
    <div className="flash warning" role="status">
      <p>The linked session is unavailable. Choose another session or continue without one.</p>
      <button type="button" className="btn-secondary" onClick={onContinue}>
        Continue without a session
      </button>
    </div>
  );
}

export { LinkedSessionNotice };
