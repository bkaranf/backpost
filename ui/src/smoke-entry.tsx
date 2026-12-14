// The check tools' bundle entry: everything app-entry.tsx registers and boots, plus the test-only
// diagnostic surface `__probe` (ui/src/Probe.tsx). Built into ui/dist/smoke.js so it never enters
// backpost/static/ui/ and never ships in the app.
import './app-entry';
import {register} from './mount';
import {Probe} from './Probe';

register('__probe', Probe);
