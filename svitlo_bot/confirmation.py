"""Confirm power transitions with two consecutive observations."""


class Confirmation:
    def __init__(self):
        self.state = 'UNKNOWN'
        self.candidate = None

    def observe(self, observation):
        state = observation['state']
        if state not in ('ON', 'OFF', 'UNKNOWN'):
            raise ValueError('Invalid state')
        if state == 'UNKNOWN':
            self.state, self.candidate = 'UNKNOWN', None
            return observation
        if state == self.state:
            self.candidate = None
            return observation
        if self.candidate and self.candidate['state'] == state:
            first = self.candidate
            self.state, self.candidate = state, None
            return {**observation, 'observed_at': first['observed_at']}
        self.candidate = observation
        return None
