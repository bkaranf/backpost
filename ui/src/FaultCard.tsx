// The fallback card of an app surface that hit a fault: an Astryx Card (role="alert") with "This page could not
// be shown.", the raw error behind Details, and Try again + Copy diagnostics buttons. tools/ui_boundary.mjs checks it.
import {useState, type ReactElement} from 'react';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import {Text} from '@astryxdesign/core/Text';
import {VStack} from '@astryxdesign/core/VStack';
import {faultText, type FaultProps} from './SurfaceBoundary';

export function FaultCard({id, error, reset}: FaultProps): ReactElement {
  const [diagNote, setDiagNote] = useState<string>('');
  const [diagBusy, setDiagBusy] = useState<boolean>(false);
  const handleCopyDiagnostics = (): void => {
    const api = (window as {pywebview?: {api?: {copy_diagnostics?: () => Promise<{ok?: boolean; text?: string}>}}}).pywebview?.api;
    if (!api || typeof api.copy_diagnostics !== 'function') {
      setDiagNote("Couldn't copy diagnostics. Try again.");
      return;
    }
    setDiagBusy(true);
    setDiagNote('');
    api.copy_diagnostics().then(
      reply => {
        setDiagBusy(false);
        const text = reply && typeof reply.text === 'string' && reply.text ? reply.text : reply?.ok ? 'Diagnostics copied.' : "Couldn't copy diagnostics. Try again.";
        setDiagNote(text);
      },
      () => {
        setDiagBusy(false);
        setDiagNote("Couldn't copy diagnostics. Try again.");
      },
    );
  };
  return (
    <Card padding={5} elevation="none" role="alert" data-surface-fault={id}>
      <VStack gap={3} hAlign="start">
        <Text type="body" weight="semibold" display="block">This page could not be shown.</Text>
        <details>
          <summary>
            <Text type="supporting" color="secondary" display="inline">Details</Text>
          </summary>
          <Text type="body" color="secondary" display="block">
            <span data-surface-fault-message="">{faultText(error)}</span>
          </Text>
        </details>
        <div style={{display: 'flex', gap: '8px', flexWrap: 'wrap'}}>
          <Button variant="secondary" label="Try again" onClick={reset} />
          <Button variant="secondary" label={diagBusy ? 'Copying…' : 'Copy diagnostics'} isDisabled={diagBusy} onClick={handleCopyDiagnostics} />
        </div>
        {diagNote ? (
          <p data-surface-fault-diag="" role="status">
            <Text type="supporting" color="secondary" display="block">{diagNote}</Text>
          </p>
        ) : null}
      </VStack>
    </Card>
  );
}
