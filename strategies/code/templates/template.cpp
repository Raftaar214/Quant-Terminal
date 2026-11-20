// Sell a 20 delta strangle at 09:30 and close it at 15:00.
#include <iostream>
#include <sstream>
#include <string>

static double askStrike(const std::string& kind) {
    std::cout << "STRIKE delta 20 " << kind << std::endl;
    std::string reply, word;
    double strike = -1;
    std::getline(std::cin, reply);
    std::istringstream(reply) >> word >> strike;
    return strike;
}

int main() {
    std::string line;
    while (std::getline(std::cin, line)) {
        std::istringstream in(line);
        std::string word, time;
        in >> word >> time;
        if (word == "STOP") break;
        if (word != "BAR") continue;
        if (time == "09:30") {
            double call = askStrike("CE"), put = askStrike("PE");
            if (call > 0 && put > 0) {
                std::cout << std::fixed;
                std::cout.precision(0);
                std::cout << "SELL CE " << call << " 1\nSELL PE " << put << " 1\nENTER 2.0" << std::endl;
                std::getline(std::cin, line);  // ID reply
            }
        }
        if (time == "15:00") std::cout << "EXIT" << std::endl;
        std::cout << "NEXT" << std::endl;
    }
    return 0;
}
