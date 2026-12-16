## ADDED Requirements

### Requirement: Read-only live farm monitor
Both desktop interfaces SHALL provide a non-modal monitor of actual planting decisions bound to the originating capture. Passive observation MUST NOT capture additional screens or click, change recognition results, write images or change calibration.

#### Scenario: A later capture replaces the current image
- **WHEN** a decision for the previous image arrives
- **THEN** it cannot draw over the new image, and closing the window unsubscribes from previews

### Requirement: Isolated still analysis and comparison
Users SHALL be able to pause the preview independently, inspect a still and explicitly compare a common target against the installed local model on the same image. Comparison MUST NOT write calibrations or issue device inputs.

#### Scenario: The model is unavailable
- **WHEN** a user asks for a comparison without a model installed
- **THEN** the monitor reports it without silently downloading or substituting simulated results

### Requirement: Actual model contribution
The monitor SHALL display model input, candidate, latency and verification outcome separately. It MUST distinguish comparison samples from real fallback requests and count a rescue only after failed conventional localization and verified adoption.

#### Scenario: A candidate is rejected
- **WHEN** the local model offers a box which fails verification
- **THEN** the box and reason are visible and no adoption or rescue is counted
