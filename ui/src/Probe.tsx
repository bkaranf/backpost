// The diagnostic surface `__probe`: an Astryx Card with a Badge and a Text that show its props.
// Registered only by ui/src/smoke-entry.tsx (never shipped in app.js); ui/smoke/mount.html loads it and
// tools/ui_mount.mjs reads it.
// A `fault` prop makes the probe throw an Error with that message while it renders (tools/ui_boundary.mjs).
import type {ReactElement} from 'react';
import {Badge} from '@astryxdesign/core/Badge';
import {Card} from '@astryxdesign/core/Card';
import {HStack} from '@astryxdesign/core/HStack';
import {Text} from '@astryxdesign/core/Text';

export interface ProbeProps {
  label?: string;
  count?: number;
  /** When set, the probe throws an Error with this message (the boundary check). */
  fault?: string;
}

export function Probe({label = '', count = 0, fault}: ProbeProps): ReactElement {
  if (fault) {
    throw new Error(fault);
  }
  return (
    <Card padding={3} data-probe="card">
      <HStack gap={2} vAlign="center">
        <Badge variant="neutral" label={<span data-probe="label">{label}</span>} />
        <Text type="body">
          <span data-probe="count">{count}</span>
        </Text>
      </HStack>
    </Card>
  );
}
