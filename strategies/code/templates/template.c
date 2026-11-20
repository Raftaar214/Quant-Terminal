/* Sell a 20 delta strangle at 09:30 and close it at 15:00. */
#include <stdio.h>
#include <string.h>

static char line[512];

static void send(const char *text) { puts(text); fflush(stdout); }

static double ask_strike(const char *kind) {
    double strike = -1;
    printf("STRIKE delta 20 %s\n", kind);
    fflush(stdout);
    if (fgets(line, sizeof line, stdin)) sscanf(line, "STRIKE %lf", &strike);
    return strike;
}

int main(void) {
    char word[32], time[16];
    while (fgets(line, sizeof line, stdin)) {
        if (sscanf(line, "%31s", word) != 1) continue;
        if (strcmp(word, "STOP") == 0) break;
        if (strcmp(word, "BAR") != 0) continue;
        sscanf(line, "%*s %15s", time);
        if (strcmp(time, "09:30") == 0) {
            double call = ask_strike("CE"), put = ask_strike("PE");
            if (call > 0 && put > 0) {
                printf("SELL CE %.0f 1\nSELL PE %.0f 1\nENTER 2.0\n", call, put);
                fflush(stdout);
                fgets(line, sizeof line, stdin); /* ID reply */
            }
        }
        if (strcmp(time, "15:00") == 0) send("EXIT");
        send("NEXT");
    }
    return 0;
}
