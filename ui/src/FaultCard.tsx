// The fallback card of an app surface that hit a fault: an Astryx Card (role="alert") with "This page hit a
// fault.", the error message as plain React text, and a "Reload this page" button that resets the boundary and mounts
// the surface again. It moved here from SurfaceBoundary.tsx; the app
// entry hands it to mount.ts (setFaultView), so the overlay bundle, whose surfaces are all quiet (no fallback),
// carries none of these Astryx components. tools/ui_boundary.mjs checks the card.
import type {ReactElement} from 'react';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import {Text} from '@astryxdesign/core/Text';
import {VStack} from '@astryxdesign/core/VStack';
import {faultText, type FaultProps} from './SurfaceBoundary';

export function FaultCard({id, error, reset}: FaultProps): ReactElement {
  return (
    <Card padding={5} elevation="none" role="alert" data-surface-fault={id}>
      <VStack gap={3} hAlign="start">
        <Text type="body" weight="semibold" display="block">This page hit a fault.</Text>
        <Text type="body" color="secondary" display="block">
          <span data-surface-fault-message="">{faultText(error)}</span>
        </Text>
        <p data-surface-fault-hint="">
          <Text type="supporting" color="secondary" display="block">
            Open Settings and press Copy diagnostics to report this.
          </Text>
        </p>
        <Button variant="secondary" label="Reload this page" onClick={reset} />
      </VStack>
    </Card>
  );
}
